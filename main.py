import os
import sys
_home = os.path.dirname(os.path.abspath(__file__))
os.environ["SENTIENT_HOME"] = _home
os.environ["SENTIENT_GAME"] = "morrowind"
os.environ["SENTIENT_GAME_ROOT"] = _home
if _home not in sys.path:
    sys.path.insert(0, _home)
import json
import sqlite3
import shutil
import prompt_generator
import morrowind_voice_adapter as sentient_voice
import socket
import re
import hashlib
import urllib.request
import urllib.error
import threading
import time
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path

# ── Modular sub-systems ───────────────────────────────────────────────────────
import mw_memory
import mw_ipc
from morrowind_adapters.normalization import normalize_observation
from sentient_core import lore_check
from sentient_core import actions, console, dialogue_context, dm_director, gameplay, llm_client
from sentient_core import heard_memory, inline_director

# --- npc-engine: Sentient NPC Engine hooks (stamped by "Sentient NPC Engine/stamp.py"; see sentient_core/npc_mind.py) ---
from sentient_core import npc_mind as _npc_mind
# Use the actual launcher runtime and verified configuration, never a guessed engine.
from sentient_core.live_map import select_launched_grounding
_launch_env = dict(os.environ)
if _launch_env.get("SENTIENT_MORROWIND_RUNTIME","").casefold()=="openmw" and not _launch_env.get("SENTIENT_MORROWIND_OPENMW_USER_CONFIG"):
    _documents = mw_ipc.get_windows_documents_folder()
    if _documents:
        _launch_env["SENTIENT_MORROWIND_OPENMW_USER_CONFIG"] = str(Path(_documents) / "My Games" / "OpenMW" / "openmw.cfg")
_GROUNDING_SELECTION = select_launched_grounding(Path(os.environ["SENTIENT_GAME_ROOT"]),
    Path(os.environ["SENTIENT_HOME"])/"npc_mind_data", _launch_env)
mw_ipc.bind_runtime_grounding(_GROUNDING_SELECTION)
_morrowind_mind = _npc_mind.configure("morrowind", os.environ["SENTIENT_HOME"], os.environ["SENTIENT_GAME_ROOT"], "sentient_core", start_background_library=False, grounding=_GROUNDING_SELECTION)
from sentient_core import presence as _presence

# --- world-engine: Sentient World Engine hooks (stamped by "Sentient World Engine/stamp_world.py") ---
from sentient_core import world_adapter as _world


def _field_or_missing(value, field, where):
    """A player/actor field as the game sent it. A missing one is logged and left empty, never invented."""
    out = str(value or "").strip()
    if not out:
        print(f"[{field.upper()} MISSING] {where}: the game sent no {field}; none was invented")
    return out


def _race_or_missing(value, where):
    """The race the game sent. A missing race is logged and left empty, never replaced with a default."""
    race = str(value or "").strip()
    if not race:
        print(f"[RACE MISSING] {where}: the game sent no race; none was invented")
    return race


def _world_call(where, fn, *args, **kwargs):
    """A hook that only feeds the world: a failure is logged with its traceback and the request goes on."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        _world.we.log_error(where, exc)
        return None


def _canonical_from_game_data(npc_id, npc_name=""):
    """Authoritative active-record lookup: no guessed display-name identity or hand-written biography."""
    try:
        adapter=_world.engine().adapter
        dossier=adapter.npc_dossier(npc_id,include_dialogue=False,include_placements=False)
        profile=adapter.record_profile(npc_id)
        if not dossier or not profile:
            return None
        base=dossier["base_record"]
        home,role,factions=profile
        try:names=json.loads(factions) if isinstance(factions,str) else list(factions or ())
        except (TypeError,ValueError):names=[]
        services=(base.get("ai_base") or {}).get("recorded_services",[])
        public=adapter.public_actor_speech(npc_id,limit=2)
        return {"source_kind":"tes3_dossier","name":base.get("name"),"race":base.get("race"),
                "class":role,"cell":home,"recorded_place":home,"faction":", ".join(str(x) for x in names if x),
                "gender":"female" if base.get("female") is True else "male" if base.get("female") is False else "",
                "services":", ".join(services),
                "home_details":f"Exact base actor {dossier['record_id']} from winning {dossier['winning_plugin']}; class {role or 'unknown'}.",
                "canon_facts":" | ".join(f"({x['plugin']}, INFO {x['info_id']}, topic {x['topic']}) {x['text'][:200]}" for x in public)}
    except (OSError,sqlite3.Error,_world.we.WorldEngineError,AttributeError) as exc:
        print(f"[NPC LORE] Active record lookup unavailable for {npc_id}: {type(exc).__name__}")
        return None


prompt_generator.bind_game_data_lore_resolver(_canonical_from_game_data)


def _world_start():
    _world.start("morrowind", os.environ["SENTIENT_GAME_ROOT"], world_dir=get_world_dir, log=print, data_dir=os.path.join(os.environ["SENTIENT_HOME"], "npc_mind_data"), lore_path=_GROUNDING_SELECTION.lore_path if _GROUNDING_SELECTION else None, grounding=_GROUNDING_SELECTION)


def _resolve_cloud_scene_label(label, cast, expected=None):
    """Exact labels and unique title-stripped aliases only, with planned-turn order."""
    key = str(label or "").strip().strip("[]").casefold()
    if not key:
        return None
    exact = [n for n in cast if n.casefold() == key]
    short = [n for n in cast if re.sub(r"\s*\([^)]*\)\s*", " ", n).strip().casefold() == key]
    matches = exact or short
    if len(matches) != 1:
        return None
    canonical = matches[0]
    if expected is not None and canonical.casefold() != expected.casefold():
        return None
    return canonical


def _static_scene_addressee_prompt(plan):
    """Give the cloud writer exact per-turn recipients; roles describe people, not targets."""
    rows = ["## Address contract for this scene",
            "Every turn addresses ONLY its named recipient. Prefer natural speech without a title or name. "
            "If directly naming someone, use that turn's recipient name, not a class label or another actor. "
            "The role of the speaker is not the role of the recipient. Do not reverse the two."]
    for index, move in enumerate(plan.moves, 1):
        speaker = plan.label(move.speaker)
        listener = "the player" if move.listener == "player" else (plan.label(move.listener) if move.listener else "the group")
        role = (plan.roles or {}).get(move.listener)
        rows.append(f"Turn {index}: {speaker} speaks TO {listener}" + (f" (recipient class: {role})" if role else "") + ".")
    return "\n".join(rows)


def _static_scene_addressee_rejection(lines, plan):
    """Reject an explicit, uniquely identifying class vocative to the wrong planned listener."""
    roles = {actor: str(role).strip().casefold() for actor, role in (plan.roles or {}).items() if role}
    for line, move in zip(lines, plan.moves):
        # Do not infer an addressee from ordinary role mentions or ambiguous titles.
        # Only an opening exact class vocative with a comma, e.g. "Scout, ...", is evidence.
        text = str(line.get("text") or "").lstrip()
        match = re.match(r'^([A-Za-z][A-Za-z -]{1,39}),\s+', text)
        if not match or move.listener not in roles or move.listener == move.speaker:
            continue
        title = match.group(1).strip().casefold()
        addressed = [actor for actor, role in roles.items() if actor != move.speaker and role == title]
        if len(addressed) == 1 and addressed[0] != move.listener:
            return ("explicit class vocative contradicts the grounded planned addressee"
                    f" (class {title!r}, actual target {addressed[0]!r}, planned {move.listener!r})")
    return ""


def _static_scene_rejection(lines, previous, planned_count):
    if len(lines) != planned_count:
        return f"record-only scene expected {planned_count} turns, got {len(lines)}"
    def tokens(value):
        return tuple(re.findall(r"[a-z0-9]+", str(value).lower()))
    from difflib import SequenceMatcher
    earlier = [tokens(value) for value in previous or ()]
    for line in lines:
        text = str(line["text"])
        for phrase in re.split(r"(?<=[.!?])\s+", text):
            if re.search(
                r"\b(?:stolen|went missing|disappeared|burned down|last (?:night|moon|winter|spring|week|year)"
                r"|years? ago|needs? repair|keeps? (?:the|a) key|you (?:must|should) (?:take|retrieve|recover)"
                r"|belongs to|(?:has|have) not left|left (?:the|with)|not here tonight"
                r"|i (?:once|heard|saw|found|carried|stood guard|moved|sent)|we (?:found|lost|sent))\b",
                phrase, re.I,
            ):
                return "asserted an incident, private location or assignment from static records"
        current = tokens(text)
        if len(current) >= 7 and any(
            len(old) >= 7 and SequenceMatcher(None, current, old, autojunk=False).ratio() >= .76
            for old in earlier
        ):
            return "repeated dialogue from the previous scene"
    return ""


def _optional_roleplay_cue(player_name, name, actor, canon, text):
    return ""


def _optional_auto_talk_style(player_name, mode, prompt, listener, canon, in_combat):
    return ""


def _gold_intents(player_line, npc_line):
    money = r"\b(?:gold|drakes?|septims?|coins?|money|cash)\b"
    def line(text): return str(text or "").casefold().replace("\u2019", "'")
    player = line(player_line)
    npc = line(npc_line)
    offers = bool(re.search(money, player)
                  and re.search(r"\b(?:take|give|pay|offer|hand|for you|here is|here's)\b", player)
                  and not re.search(r"\b(?:if|when|later|would|will|show|look)\b|\bi'll\b", player))
    asks = bool(re.search(money, npc) and
                re.search(r"\b(?:give me|hand (?:me|over)|bring me|pay (?:me|up)|costs?|price is|fee is)\b", npc))
    gives = bool(re.search(money, npc) and
                 re.search(r"\b(?:take|accept|here (?:is|are)|as your reward)\b", npc)
                 and not re.search(r"\b(?:do not|don't|would|could|if|when)\b", npc))
    return offers, asks, gives


def _trade_proposal(requested, offered, prompt, reply, request):
    """Validate a proposal only. The game owns actual inventory effects and receipts."""
    if len(requested) + len(offered) != 1:
        return None
    direction, item = ("player_to_npc", requested[0]) if requested else ("npc_to_player", offered[0])
    if not isinstance(item, dict):
        return None
    item_id = str(item.get("id") or "").strip().casefold()
    count = item.get("count")
    if not item_id or type(count) is not int or not 1 <= count <= 100000 or is_protected_quest_item(item_id):
        return None
    source = request.get("player_data" if requested else "target_data")
    if not isinstance(source, dict):
        return None
    match = next((x for x in source.get("inventory") or [] if isinstance(x, dict)
                  and str(x.get("id") or "").casefold() == item_id), None)
    if match is None:
        return None
    try:
        if int(match.get("count") or 0) < count:
            return None
    except (ValueError, TypeError):
        return None
    if item_id == "gold_001":
        player_gives, npc_asks, npc_gives = _gold_intents(prompt, reply)
        if (requested and not (player_gives or npc_asks)) or (offered and not npc_gives):
            return None
    else:
        name = str(match.get("name") or item_id).casefold()
        words = str(reply or "").casefold()
        said_item = re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", words)
        transfer_words = (r"\b(?:give me|hand me|bring me|i accept|i'll take)\b" if requested
                          else r"\b(?:take|accept|here is|here are|i give you)\b")
        if not said_item or not re.search(transfer_words, words):
            return None
    return {"direction": direction, "item": {"id": item_id, "count": count,
            "name": str(match.get("name") or item_id)}}


def _trade_receipt(data, npc_id):
    if not isinstance(data, dict) or str(data.get("npc") or "").casefold() != str(npc_id).casefold():
        return None
    direction = data.get("direction")
    status = data.get("status")
    count = data.get("count")
    item_id = str(data.get("id") or "").strip().casefold()
    if (direction not in ("player_to_npc", "npc_to_player") or status not in ("moved", "declined")
            or type(count) is not int or not 1 <= count <= 100000 or not item_id or is_protected_quest_item(item_id)):
        return None
    name = str(data.get("name") or item_id).strip()[:100]
    name = re.sub(r"[^\w .,'()-]", "", name) or item_id
    what = f"{count} drakes" if item_id == "gold_001" else (name if count == 1 else f"{name}, {count} of them")
    if status == "declined":
        return ("The player declined to give " + what, "Very well. Keep it, then.") if direction == "player_to_npc" else (
                "The player declined the NPC's offer of " + what, "Very well. I'll keep it.")
    if direction == "player_to_npc":
        return "The player gave this NPC " + what, "I've received " + what + " from you."
    return "This NPC gave the player " + what, "I gave you " + what + ". It's yours now."


def _actor_public_evidence(adapter, record_id, name, utterance="", limit=2):
    """Exact actor-linked public sources and winning class metadata; no current inventory/quest claims."""
    dossier = adapter.npc_dossier(record_id, include_dialogue=False, include_placements=False)
    description = dossier.get("class_description") or {}
    cards = []
    base = dossier.get("base_record") or {}
    ai_base = base.get("ai_base")
    if ai_base is not None:
        services = ai_base.get("recorded_services") or []
        if services:
            cards.append(f"{name} — verified base service flags: {', '.join(services)}. "
                         "These are recorded capabilities, not proof of current stock, price or willingness.")
        else:
            cards.append(f"{name} — no base merchant or service flags. Never invent a service offer.")
    text = str(description.get("description") or "").strip()
    if len(text.split()) > 4:
        cards.append(f"{name} — recorded class description ({description['plugin']}, {description['key']}; general skills and values, not a personal history): {text[:340]}")
    rows = list(adapter.public_actor_speech(record_id, limit=5))
    q = str(utterance or "").casefold()
    tokens = {w for w in re.findall(r"[a-z]{4,}", q) if w not in {"what","know","about","would","think","should","there","their","here","your"}}
    if tokens:
        rows.sort(key=lambda r: -len(tokens.intersection(re.findall(r"[a-z]{4,}", (r["topic"]+" "+r["text"]).casefold()))))
    for r in rows[:limit]:
        cards.append(f"Public authored speech for {name} only ({r['plugin']}, topic {r['topic']}, winning INFO {r['info_id']}; quotation is not a triggered event or current stock): {r['text'][:320]}")
    return cards


def _grounded_actor_identity_reply(adapter, record_id, npc_name, utterance, active_cell=""):
    """Answer explicit factual introductions and service inquiries from winning base records."""
    q = " ".join(str(utterance or "").casefold().replace("’", "'").split())
    # No substitution for requests to perform a service, creative roleplay, opinions or quest actions.
    identify = bool(re.search(r"\b(?:tell me about yourself|tell me about your background|what(?:'s| is) your name|who are you)\b", q))
    service = bool(re.search(r"\b(?:what (?:sort|kind|type) of services|what services|what business do you conduct|what is your trade|what do you sell)\b", q))
    if not (identify or service):
        return None
    if re.search(r"\b(?:please|would you|can you|could you)\s+(?:give|sell|buy|repair|train|teach|unlock|send|take)\b", q):
        return None
    d = adapter.npc_dossier(record_id, include_dialogue=False, include_placements=False)
    base = d.get("base_record") or {}
    if not base or not base.get("name"):
        return None
    name = str(npc_name or base["name"]).strip()
    role = str(base.get("class") or "").strip()
    flags = list(dict.fromkeys((base.get("ai_base") or {}).get("recorded_services") or []))
    goods = [x for x in flags if x in ("weapons","armor","clothing","books","ingredients","potions","magic items",
                                      "miscellaneous goods","apparatus","lights","lockpicks","probes")]
    skills = [label for key,label in (("repair items","repairs"),("repair service","repairs"),("training","training"),
                                      ("spells","spells"),("enchanting","enchanting"),("spellmaking","spellmaking"))
              if key in flags]
    skills = list(dict.fromkeys(skills))
    def join(items):
        return ", ".join(items[:-1]) + (" and " if len(items)>1 else "") + items[-1] if items else ""
    bits = []
    if identify:
        if role and role.casefold() not in ("unknown","none"):
            role = re.sub(r"\s+Service$", "", role, flags=re.I).lower()
            article = "an" if role[:1] in "aeiou" else "a"
            bits.append(f"I'm {name}, {article} {role}.")
        else:
            bits.append(f"I'm {name}.")
    if service or (identify and "business" in q):
        if goods:
            bits.append(f"I deal in {join(goods)}.")
        if skills:
            bits.append(f"I also provide {join(skills)}." if goods else f"My services include {join(skills)}.")
        # No base service bit is not proof of no scripted service; let exact authored dialogue
        # or a grounded model answer a specific service query when the base record is silent.
        if not goods and not skills and not identify:
            return None
    if identify and "business" in q and not goods and not skills:
        bits.append("What did you wish to discuss?")
    return " ".join(bits) or None


def _open_mic_group_evidence(adapter, participants, place, utterance):
    """Resolve roles and places from the same read-only Morrowind records as direct talk."""
    cards = []
    for actor in participants:
        record_id = str(actor.get("raw_id") or actor.get("id") or "").split("#", 1)[0]
        record = adapter.record_profile(record_id)
        if not record:
            continue
        home, role, factions = record
        name = actor.get("name") or record_id
        if role:
            cards.append(f"{name} has recorded class {role}.")
        cards.extend(_actor_public_evidence(adapter, record_id, name, utterance, limit=1))
        # Home layouts are owner-specific. A group-wide prompt cannot expose them
        # to every speaker merely because one resident is present.
    for card in adapter.public_place_records(adapter.public_places_mentioned(utterance), limit=3).values():
        cards.append(f"Public geography/services for {card['place']}: {card['fact']}")
    return cards


def _world_scene_history(listen_mem, is_continue):
    if not is_continue:
        return []
    return [ln for t in (listen_mem.get("short_term") or []) if isinstance(t, dict) and t.get("role") == "model"
            for ln in str(t.get("text") or "").splitlines() if ln.strip()][-6:]


def _world_listen_plan(world_id, participants, request_data, perception, n_lines, player_text, is_continue, place,
                       choice=None, direction=(), story=None):
    """The world's plan for this group, as the AI DM directed it (choice, direction, story). Raises on failure: the
    scene then fails visibly."""
    return _world.plan_listen(world_id, participants, request_data, (perception or {}).get("presence") or "", n_lines,
                              player_text=player_text, is_continue=is_continue, place=place,
                              quotes=() if choice is not None else _world.quotes_for(world_id, participants, place),
                              choice=choice, direction=direction, story=story)


def _world_bark_speaker(display_name, raw_npc_id, target_data, creature):
    speaker = {**(target_data if isinstance(target_data, dict) else {}), "name": display_name,
               "raw_id": str(raw_npc_id or "").split("#", 1)[0]}
    if creature:
        speaker["type"] = "Creature"
    return speaker


def _world_bark_plan(world_id, display_name, raw_npc_id, target_data, request_data, private, place, creature,
                     choice=None, angle="", lines=1):
    return _world.plan_bark(world_id, _world_bark_speaker(display_name, raw_npc_id, target_data, creature), request_data,
                            "hidden" if private else "near", place=place, choice=choice, angle=angle, lines=lines)
# --- end world-engine ---


_PAIR_RECENT_LINES: dict = {}  # lines a pair already said in earlier scenes

def _presence_listen(perception, participants, request_data):
    """Smart presence radius: face to face, nearby or hidden decides how a group's talk treats the player."""
    out = _presence.apply_listen(perception, participants, request_data)
    print(f"[SENTIENT PRESENCE] listen scene: player {out.get('presence', '?')} (~{out.get('min_distance')} units)")
    return out


def _npc_mind_bind(api_key, model_name):
    """The engine's background writing and one-line fixes use the player's own provider and model."""
    m = _npc_mind.mind()
    if m is not None:
        m.bind_llm(lambda system, history, n: call_gemini_api(api_key, model_name, system, history, max_tokens=n))


def _npc_mind_review(speaker, sentence, player_text):
    m = _npc_mind.mind()
    if m is None:
        return sentence
    return _npc_mind.safe(m.review_sentence, speaker.npc_id, speaker.name, sentence, player_text, speaker.is_creature,
                          default=sentence)


def _npc_mind_finish(speaker, reply, streamed, player_text):
    m = _npc_mind.mind()
    if m is None or not reply:
        return reply
    texts = [str(item.get("text", "")) for item in streamed] if streamed is not None else None
    return _npc_mind.safe(m.finish_reply, speaker.npc_id, speaker.name, reply, texts, player_text, speaker.is_creature,
                          default=reply)


def _npc_mind_deflect(speaker):
    m = _npc_mind.mind()
    fallback = "Let's talk about something else."
    return _npc_mind.safe(m.deflection, speaker.npc_id, speaker.name, default=fallback) if m else fallback


def _npc_mind_llm_default():
    """The DM page can be used before anyone has talked: bind the player's own configured model from .env."""
    try:
        api_key, model_name, _fallback, _light = parse_env()
    except Exception:
        return
    if model_name:
        _npc_mind_bind(api_key, model_name)


_npc_mind.set_llm_fallback(_npc_mind_llm_default)


def _npc_mind_world(command, world_id, parent_world_id, request_data):
    """Each save keeps its own NPC-engine state (gossip, DM notes, who lives with you, what NPCs make of you),
    frozen and restored together with the game's own memories."""
    m = _npc_mind.mind()
    if m is None:
        return
    try:
        if command in ("save_game", "save_checkpoint", "quicksave"):
            new = request_data.get("new_session_id")
            new = sanitize_world_id(new) if new else ""
            m.save_game(world_id, new if new != world_id else "")
        elif command == "fork":
            m.fork_save(sanitize_world_id(request_data.get("old_world_id", "default")),
                        sanitize_world_id(request_data.get("new_world_id") or ""))
        elif request_data.get("world_id"):
            m.set_save(world_id, sanitize_world_id(parent_world_id) if parent_world_id else "",
                       command in ("load_game", "quickload"))
    except Exception as e:
        print(f"[NPC ENGINE] per-save state: {e}")
# --- end npc-engine ---
from sentient_core.actions import is_protected_quest_item, process_npc_action_tags
from sentient_core.compat import LegacyRuntimeBridge
from sentient_core.conversation import (
    ConversationSessions,
    compose_turn_message,
    conversation_signature,
    fingerprint,
    parse_multi_speaker_lines,
)
from sentient_core.http_local import urlopen_local
from sentient_core.model_stream import StreamStopped, parse_engine_action_tags, stream_lines, stream_sentences, stream_text
from sentient_core.snapshot import gate_addressees, read_scene_authority
from sentient_core.settings import debug_enabled, read_setting
from sentient_core import fieldcraft
from sentient_core.lessons import clear_lessons, lesson_turn
from sentient_core.vision import BackgroundVisionGate, BackgroundVisionObservation
from mw_memory import memory_write_lock, get_world_dir, get_primary_config_dir, ensure_world_dir

_canonical_bridge = LegacyRuntimeBridge()
_vision_gate = BackgroundVisionGate()
_conversations = ConversationSessions()


def _payload_command(payload):
    try:
        value = json.loads(payload) if isinstance(payload, str) else payload
        return str(value.get("command", "")).lower() if isinstance(value, dict) else ""
    except Exception:
        return ""


def ingest_live_payload(payload, engine):
    """Record canonical telemetry while preserving the legacy response path."""
    command = _payload_command(payload)
    if command == "player_pose":
        return None
    chat_commands = {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}
    if command in chat_commands:
        _vision_gate.begin_chat()
    if command in {"background_vision", "vision_observation"} and not _vision_gate.can_start_background_probe():
        request_id = ""
        try:
            value = json.loads(payload) if isinstance(payload, str) else payload
            request_id = str(value.get("request_id") or value.get("event_id") or "")
        except Exception:
            pass
        return {"event_id": request_id, "vision_blocked": True, "event_type": "vision.paused"}
    result = _canonical_bridge.ingest(payload, engine)
    if isinstance(result, dict) and command in chat_commands:
        result["vision_chat_active"] = True
    return result


CORE_SHADOW_COMMANDS = {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}


def _log_core_shadow(req_obj, response):
    """Log the core's perception decision beside the legacy response. Never changes the response."""
    try:
        if not isinstance(req_obj, dict):
            return
        command = str(req_obj.get("command", "")).lower()
        if command not in CORE_SHADOW_COMMANDS:
            return
        request_id = req_obj.get("request_id") or req_obj.get("requestId") or ""
        context = req_obj.get("_canonical_context")
        core = context.get("core_scene") if isinstance(context, dict) else None
        if not isinstance(core, dict):
            print(f"[SENTIENT CORE SHADOW] cmd={command} request={request_id} core=none (no canonical context)")
            return
        if "error" in core:
            print(f"[SENTIENT CORE SHADOW] cmd={command} request={request_id} core_error={core['error']}")
            return
        legacy_mode = None
        try:
            decoded = json.loads(response) if isinstance(response, str) else None
            if isinstance(decoded, dict):
                legacy_mode = decoded.get("mode")
        except Exception:
            legacy_mode = None
        core_detected = bool(core.get("detected_player"))
        divergent = (
            (legacy_mode == "eavesdrop" and core_detected)
            or (legacy_mode == "player_speak" and not core_detected)
        )
        print(
            f"[SENTIENT CORE SHADOW] cmd={command} request={request_id} "
            f"core_mode={core.get('mode')} core_npcs={len(core.get('npc_ids', []))} "
            f"core_detected={core_detected} legacy_mode={legacy_mode or 'n/a'} "
            f"divergent={'yes' if divergent else 'no'}"
        )
    except Exception as exc:
        print(f"[SENTIENT CORE SHADOW WARNING] {exc}")

def init_windows_terminal():
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            # Clear ENABLE_QUICK_EDIT_MODE (0x0040) and set ENABLE_EXTENDED_FLAGS (0x0080)
            h_stdin = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(h_stdin, ctypes.byref(mode)):
                new_mode = (mode.value & ~0x0040) | 0x0080
                kernel32.SetConsoleMode(h_stdin, new_mode)
            # Enable ENABLE_VIRTUAL_TERMINAL_PROCESSING (0x0004) for full ANSI colors
            h_stdout = kernel32.GetStdHandle(-11) # STD_OUTPUT_HANDLE
            out_mode = ctypes.c_ulong()
            if kernel32.GetConsoleMode(h_stdout, ctypes.byref(out_mode)):
                kernel32.SetConsoleMode(h_stdout, out_mode.value | 0x0004)
        except Exception:
            pass

init_windows_terminal()
disable_windows_quickedit = init_windows_terminal

_PROBLEM_TAG = re.compile(r"^\s*\[[^\]]*\b(ERROR|WARNING)\]")

class Logger(object):
    """daemon_debug.log gets every line. The console window gets only the plain-language
    feed (sentient_core.console), which includes each error and warning."""

    def __init__(self, filename="daemon_debug.log"):
        self.filename = filename
        # Each daemon start begins a fresh log. The previous session is kept as
        # daemon_debug.log.old, so the run before a restart stays readable.
        if os.path.exists(filename) and os.path.getsize(filename) > 0:
            try:
                # One step, so a log still held open by an older daemon keeps both
                # files intact (this start then appends) instead of losing the .old copy.
                os.replace(filename, filename + ".old")
            except OSError:
                pass
        self.log = open(filename, "a", encoding="utf-8", errors="ignore")
        self.log.write(f"\n--- DAEMON STARTED AT {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        self.log.flush()

    def write(self, message):
        self.log.write(message)
        self.log.flush()
        for line in str(message).splitlines():
            if line.startswith("Traceback (most recent call last):"):
                console.feed("Unexpected error. The details are in daemon_debug.log.", "error", log=False)
                continue
            problem = _PROBLEM_TAG.match(line)
            if problem:
                console.feed(console.plain(line), "error" if problem.group(1) == "ERROR" else "warn", log=False)

    def flush(self):
        self.log.flush()

def global_exception_handler(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    import traceback
    tb_lines = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))
    banner = f"""
================================================================================
[AI CORE DIAGNOSTIC REPORT]
AN UNHANDLED ERROR OCCURRED IN THE SENTIENT MORROWIND DAEMON!
Please copy and send 'daemon_debug.log' to the developer for examination:
--------------------------------------------------------------------------------
{tb_lines}================================================================================
"""
    sys.stdout.write(banner)
    sys.stdout.flush()

def install_daemon_logging():
    """Route every line and uncaught error into daemon_debug.log, and show the
    plain-language feed (sentient_core.console) on the console this daemon started with.

    Called only from main(), so importing this module (tests, probes, tools) never
    rotates the live log or writes a false "DAEMON STARTED" header.
    """
    console.attach(sys.stdout)
    sys.stdout = Logger()
    sys.stderr = sys.stdout
    sys.excepthook = global_exception_handler

ENV_PATH = ".env"
should_shutdown = False
# memory_write_lock imported from mw_memory
bg_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="AICoreBG")
# One ordered voice lane. Text generation continues on the requesting thread.
_mwse_scene_voice = ThreadPoolExecutor(max_workers=1, thread_name_prefix="MWSESceneVoice")
server_socket = None
_shutdown_ref: list[bool] = [False]   # shared mutable ref for mw_ipc

LLM_CONFIG = llm_client.LLM_CONFIG

def parse_env():
    env_file = None
    for candidate in [ENV_PATH, ".env.txt"]:
        if os.path.exists(candidate):
            env_file = candidate
            break

    # Keep first launch friendly for a manual/Nexus install.  The public archive
    # ships a safe local-model template, so create the user's editable .env on
    # demand instead of making them perform a rename/copy step.  Never replace an
    # existing .env or .env.txt: user credentials and provider choices win.
    if env_file is None and os.path.exists("env_template.txt"):
        try:
            shutil.copyfile("env_template.txt", ENV_PATH)
            env_file = ENV_PATH
            print("[AI CORE] Created .env from env_template.txt; review it in the control panel if needed.")
        except OSError as exc:
            print(f"[AI CORE WARNING] Could not create .env from env_template.txt: {exc}")

    if not env_file:
        print(f"[AI CORE ERROR] .env file not found in: {os.path.abspath('.')}")
        print("[AI CORE ERROR] Please open 'env_template.txt', paste your API key, and rename it to '.env'.")
        return None, None, None, None
        
    api_key = ""
    model_name = "gemini-2.5-flash"
    fallback_model = "gemini-2.5-flash-lite"
    lightweight_model = "google/gemma-4-e2b"
    provider = "gemini"
    openrouter_api_key = ""
    openrouter_model = "nvidia/nemotron-3.5-super-vl:free"
    local_llm_url = "http://localhost:11434/v1"
    local_llm_model = "google/gemma-4-e2b"
    local_llm_api_key = "ollama"
    
    env_dict = {}
    try:
        with open(env_file, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    env_dict[k.strip()] = v.strip()
                if line.startswith("API_PROVIDER="):
                    provider = line.split("API_PROVIDER=", 1)[1].strip().lower()
                elif line.startswith("GEMINI_API_KEY="):
                    api_key = line.split("GEMINI_API_KEY=", 1)[1].strip()
                elif line.startswith("PRIMARY_MODEL="):
                    model_name = line.split("PRIMARY_MODEL=", 1)[1].strip()
                elif line.startswith("MODEL_NAME="):
                    model_name = line.split("MODEL_NAME=", 1)[1].strip()
                elif line.startswith("FALLBACK_MODEL="):
                    fallback_model = line.split("FALLBACK_MODEL=", 1)[1].strip()
                elif line.startswith("LIGHTWEIGHT_MODEL="):
                    lightweight_model = line.split("LIGHTWEIGHT_MODEL=", 1)[1].strip()
                elif line.startswith("OPENROUTER_API_KEY="):
                    openrouter_api_key = line.split("OPENROUTER_API_KEY=", 1)[1].strip()
                elif line.startswith("OPENROUTER_MODEL="):
                    openrouter_model = line.split("OPENROUTER_MODEL=", 1)[1].strip()
                elif line.startswith("LOCAL_LLM_URL="):
                    local_llm_url = line.split("LOCAL_LLM_URL=", 1)[1].strip()
                elif line.startswith("LOCAL_LLM_MODEL="):
                    local_llm_model = line.split("LOCAL_LLM_MODEL=", 1)[1].strip()
                elif line.startswith("LOCAL_LLM_API_KEY="):
                    local_llm_api_key = line.split("LOCAL_LLM_API_KEY=", 1)[1].strip()
    except Exception as e:
        print(f"[AI CORE ERROR] Error reading {env_file}: {e}")
        return None, None, None, None

    # Initialize modular voice framework
    sentient_voice.init_voice_config(env_dict)

    # An explicit provider selection must never silently change.
    if "API_PROVIDER" not in env_dict and provider == "gemini":
        if openrouter_api_key and openrouter_api_key not in ("YOUR_API_KEY_HERE", "YOUR_OPENROUTER_API_KEY_HERE") and not api_key:
            provider = "openrouter"
        elif local_llm_url and local_llm_url != "http://localhost:11434/v1" and not api_key:
            provider = "local"

    if provider == "gemini":
        api_key = (os.environ.get("GEMINI_API_KEY") or api_key or "").strip()
    if provider not in ("local", "gemini", "openrouter"):
        print("[AI CORE ERROR] Unsupported provider in this portable build.")
        return None, None, None, None
    if provider == "openrouter":
        openrouter_api_key = (os.environ.get("OPENROUTER_API_KEY") or openrouter_api_key).strip()
        openrouter_model = (os.environ.get("OPENROUTER_MODEL") or openrouter_model).strip()

    LLM_CONFIG["provider"] = provider
    LLM_CONFIG["game_data_bios"] = env_dict.get("NPC_BIO_MODE", "game_data").strip().lower() == "game_data"
    LLM_CONFIG["openrouter_daily_gemini_fallback"] = (
        env_dict.get("OPENROUTER_DAILY_GEMINI_FALLBACK", "").strip().lower() in ("1", "true", "yes", "on")
    )
    gemini_daily_key = (os.environ.get("GEMINI_API_KEY") or api_key).strip()
    LLM_CONFIG["daily_cap_gemini_key"] = gemini_daily_key if gemini_daily_key and not gemini_daily_key.startswith("YOUR_") else ""
    LLM_CONFIG["daily_cap_gemini_model"] = model_name
    LLM_CONFIG["openrouter_api_key"] = openrouter_api_key
    LLM_CONFIG["openrouter_model"] = openrouter_model or model_name
    LLM_CONFIG["local_llm_url"] = local_llm_url
    LLM_CONFIG["local_llm_model"] = local_llm_model or model_name
    LLM_CONFIG["local_llm_api_key"] = local_llm_api_key

    if provider == "openrouter":
        if not openrouter_api_key or openrouter_api_key in ("YOUR_API_KEY_HERE", "YOUR_OPENROUTER_API_KEY_HERE"):
            print(f"[AI CORE ERROR] OPENROUTER_API_KEY in your {env_file} file is empty or placeholder!")
            print("[AI CORE ERROR] Please update .env with your key from https://openrouter.ai/keys")
            return None, None, None, None
        api_key = openrouter_api_key
        model_name = openrouter_model or model_name
        fallback_model = openrouter_model or model_name
        lightweight_model = openrouter_model or model_name
    elif provider == "local":
        api_key = local_llm_api_key or "local"
        model_name = local_llm_model or model_name
        fallback_model = local_llm_model or model_name
        lightweight_model = local_llm_model or model_name
    else:
        if not api_key or api_key in ("YOUR_API_KEY_HERE", "YOUR_GEMINI_API_KEY_HERE"):
            print(f"[AI CORE ERROR] GEMINI_API_KEY in your {env_file} file is empty or set to the default placeholder!")
            print(f"[AI CORE ERROR] Please update {env_file} with your actual Gemini API key from https://aistudio.google.com/")
            return None, None, None, None

    LLM_CONFIG["api_key"] = api_key
    LLM_CONFIG["model_name"] = model_name
    LLM_CONFIG["fallback_model"] = fallback_model
    LLM_CONFIG["lightweight_model"] = lightweight_model
        
    return api_key, model_name, fallback_model, lightweight_model

# get_primary_config_dir and get_world_dir are imported from mw_memory.
def open_db(world_id):  # forwarder → mw_memory.open_db
    return mw_memory.open_db(world_id)


def check_and_import_game_database(world_id):  # forwarder → mw_memory
    return mw_memory.check_and_import_game_database(world_id)


def check_and_import_custom_lore(world_id):  # forwarder → mw_memory
    return mw_memory.check_and_import_custom_lore(world_id)


def fork_world_memories(old_world_id, new_world_id):  # forwarder → mw_memory
    return mw_memory.fork_world_memories(old_world_id, new_world_id)


def get_clean_name_for_display(world_id, entity_id, name, **kwargs):  # forwarder → mw_memory
    return mw_memory.get_clean_name_for_display(world_id, entity_id, name, **kwargs)


def get_clean_memory_file_prefix(world_id, entity_id):
    if entity_id == "Narrator":
        return "Narrator"
    if entity_id == "Eavesdrop_Session":
        return "Eavesdrop_Session"
        
    base_id = entity_id
    while base_id and base_id[-1].isdigit():
        base_id = base_id[:-1]
        
    npc_name = base_id
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT name FROM game_database WHERE id = ?;"
        try:
            cursor.execute(sql, (base_id,))
            row = cursor.fetchone()
            if row and row[0]:
                npc_name = row[0]
        except Exception as e:
            print(f"[ERROR] SQL get_clean_memory_file_prefix error: {e}")
        db.close()
        
    display_name = get_clean_name_for_display(world_id, entity_id, npc_name)
    
    clean_name = ""
    for c in display_name:
        if c in '\\/:*?"<>|':
            clean_name += '_'
        elif c == ' ':
            clean_name += '_'
        else:
            clean_name += c
            
    return f"Memory_{clean_name}"

def save_memory(world_id, entity_id, mem):
    def _sanitize_st(entry):
        if isinstance(entry, dict):
            return {**entry, "text": clean_utf8_to_ansi(entry.get("text", ""))}
        return clean_utf8_to_ansi(str(entry))

    clean_st = [_sanitize_st(e) for e in mem.get("short_term", [])]
    clean_chunks = [clean_utf8_to_ansi(e) for e in mem.get("intermediate_chunks", [])]
    clean_lt = clean_utf8_to_ansi(mem.get("long_term_summary", ""))
    clean_perm = [clean_utf8_to_ansi(e) for e in mem.get("permanent_entries", [])]

    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        try:
            with memory_write_lock:
                cursor.execute(
                    "DELETE FROM character_memory WHERE world_id = ? AND LOWER(npc_id) = LOWER(?);",
                    (world_id, entity_id),
                )
                cursor.execute(
                    """INSERT OR REPLACE INTO character_memory
                       (world_id, npc_id, long_term_summary, intermediate_chunks, short_term, permanent_entries)
                       VALUES (?, ?, ?, ?, ?, ?);""",
                    (
                        world_id,
                        entity_id,
                        clean_lt,
                        json.dumps(clean_chunks),
                        json.dumps(clean_st),
                        json.dumps(clean_perm),
                    ),
                )
                db.commit()
            heard_memory.remember_memory_entries(world_id, entity_id, "", clean_st)
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save memory to SQLite: {e}")
        db.close()


def load_memory(world_id, entity_id):
    """No AI summaries: stored long-term summaries and chunks are never loaded (and the next save clears them)."""
    data = _load_memory_with_summaries(world_id, entity_id)
    data["long_term_summary"] = ""
    data["intermediate_chunks"] = []
    return data


def _load_memory_with_summaries(world_id, entity_id):
    loaded = False
    mem = {
        "long_term_summary": "",
        "intermediate_chunks": [],
        "short_term": [],
        "permanent_entries": []
    }
    
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT long_term_summary, intermediate_chunks, short_term, permanent_entries, world_id FROM character_memory WHERE LOWER(npc_id) = LOWER(?) AND world_id = ? LIMIT 1;"
        try:
            cursor.execute(sql, (entity_id, world_id))
            row = cursor.fetchone()
            if row:
                mem["long_term_summary"] = row[0] or ""
                mem["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                raw_st = json.loads(row[2]) if row[2] else []
                raw_st, _ = mw_memory.clean_short_term_turns(raw_st)
                mem["short_term"] = [
                    m for m in raw_st
                    if not (
                        isinstance(m, dict)
                        and (
                            (m.get("text") or "").strip().startswith("Speak a short (1-2 sentences)")
                            or (m.get("text") or "").strip().startswith("Deliver an in-character initial greeting")
                        )
                    )
                ]
                mem["permanent_entries"] = json.loads(row[3]) if row[3] else []
                loaded = True
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load memory from SQLite: {e}")
        db.close()
        
    if not loaded:
        prefix = get_clean_memory_file_prefix(world_id, entity_id)
        world_dir = get_world_dir(world_id)
        if entity_id not in ("Narrator", "Eavesdrop_Session"):
            npc_folder_name = prefix
            if npc_folder_name.startswith("Memory_"):
                npc_folder_name = npc_folder_name[7:]
            target_dir = os.path.join(world_dir, "NPCs", npc_folder_name)
        else:
            target_dir = world_dir
            
        fst_p = os.path.join(target_dir, f"{prefix}_ShortTerm.json")
        fint_p = os.path.join(target_dir, f"{prefix}_Intermediate.json")
        flt_p = os.path.join(target_dir, f"{prefix}_LongTerm.json")
        fperm_p = os.path.join(target_dir, f"{prefix}_Permanent.json")
        
        if os.path.exists(fst_p) and os.path.exists(fint_p) and os.path.exists(flt_p) and os.path.exists(fperm_p):
            try:
                with open(fst_p, 'r', encoding='utf-8') as f:
                    raw_st = json.load(f).get("short_term", [])
                    mem["short_term"] = [
                        m for m in raw_st 
                        if not (m.get("text") or "").strip().startswith("Speak a short (1-2 sentences)")
                        and not (m.get("text") or "").strip().startswith("Deliver an in-character initial greeting")
                    ]
                with open(fint_p, 'r', encoding='utf-8') as f:
                    mem["intermediate_chunks"] = json.load(f).get("intermediate_chunks", [])
                with open(flt_p, 'r', encoding='utf-8') as f:
                    mem["long_term_summary"] = json.load(f).get("long_term_summary", "")
                with open(fperm_p, 'r', encoding='utf-8') as f:
                    mem["permanent_entries"] = json.load(f).get("permanent_entries", [])
                loaded = True
                save_memory(world_id, entity_id, mem)
            except Exception as e:
                print(f"[AI CORE ERROR] Error reading memory files: {e}")
        else:
            legacy_p = os.path.join(world_dir, f"ai_memory_{entity_id}.json")
            if not os.path.exists(legacy_p):
                legacy_p = os.path.join(world_dir, f"Memory_{prefix}.json")
            if os.path.exists(legacy_p):
                try:
                    with open(legacy_p, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        mem["long_term_summary"] = data.get("long_term_summary", "")
                        mem["intermediate_chunks"] = data.get("intermediate_chunks", [])
                        mem["short_term"] = data.get("short_term", [])
                        mem["permanent_entries"] = data.get("permanent_entries", [])
                    loaded = True
                    print(f"[AI CORE HUB] Fallback loaded memory from legacy JSON for '{entity_id}'")
                    save_memory(world_id, entity_id, mem)
                except Exception as e:
                    print(f"[AI CORE ERROR] Error reading legacy memory file: {e}")
                    
    return mem

def save_action_log(world_id, act):
    # Sanitize all tiers before saving so no raw Unicode curly quotes reach SQLite
    clean_short = [clean_utf8_to_ansi(e) for e in act.get("short_term", [])]
    clean_intermediate = [clean_utf8_to_ansi(e) for e in act.get("intermediate_chunks", [])]
    clean_longterm = clean_utf8_to_ansi(act.get("long_term_summary", ""))
    
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = """INSERT OR REPLACE INTO action_logs 
                 (world_id, long_term_summary, intermediate_chunks, short_term) 
                 VALUES (?, ?, ?, ?);"""
        try:
            with memory_write_lock:
                cursor.execute(sql, (
                    world_id,
                    clean_longterm,
                    json.dumps(clean_intermediate),
                    json.dumps(clean_short)
                ))
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save ActionLog to SQLite: {e}")
        db.close()

def load_dm_state(world_id):
    state = {
        "archetype": "The Vvardenfell Chronicler",
        "mood": "Immersive",
        "notes": "Chronicle initiated. Observing Vvardenfell."
    }
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT archetype, mood, notes FROM dm_campaign_state WHERE world_id = ? LIMIT 1;"
        try:
            cursor.execute(sql, (world_id,))
            row = cursor.fetchone()
            if row:
                state["archetype"] = row[0] or "The Vvardenfell Chronicler"
                state["mood"] = row[1] or "Immersive"
                state["notes"] = row[2] or ""
            else:
                state["archetype"] = "The Vvardenfell Chronicler"
                state["notes"] = "Chronicle initiated. Observing Vvardenfell."
                state["mood"] = "Immersive"
                
                cursor.execute("INSERT OR REPLACE INTO dm_campaign_state (world_id, archetype, mood, notes) VALUES (?, ?, ?, ?);",
                               (world_id, state["archetype"], state["mood"], state["notes"]))
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load/init dm_state: {e}")
        db.close()
    return state

def save_dm_state(world_id, state):
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = """INSERT INTO dm_campaign_state (world_id, archetype, mood, notes) VALUES (?, ?, ?, ?)
                 ON CONFLICT(world_id) DO UPDATE SET archetype=excluded.archetype, mood=excluded.mood, notes=excluded.notes;"""
        try:
            cursor.execute(sql, (world_id, state.get("archetype", "The Vvardenfell Chronicler"), state.get("mood", "Immersive"), state.get("notes", "")))
            db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save dm_state: {e}")
        db.close()


def load_action_log(world_id):
    """No AI summaries: stored long-term summaries and chunks are never loaded (and the next save clears them)."""
    data = _load_action_log_with_summaries(world_id)
    data["long_term_summary"] = ""
    data["intermediate_chunks"] = []
    return data


def _load_action_log_with_summaries(world_id):
    loaded = False
    act = {
        "long_term_summary": "",
        "intermediate_chunks": [],
        "short_term": []
    }
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT long_term_summary, intermediate_chunks, short_term FROM action_logs WHERE world_id = ? LIMIT 1;"
        try:
            cursor.execute(sql, (world_id,))
            row = cursor.fetchone()
            if row:
                act["long_term_summary"] = row[0] or ""
                act["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                act["short_term"] = json.loads(row[2]) if row[2] else []
                loaded = True
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load ActionLog: {e}")
        db.close()
        
    if not loaded:
        world_dir = get_world_dir(world_id)
        fst_p = os.path.join(world_dir, "Global_Action_ShortTerm.json")
        fint_p = os.path.join(world_dir, "Global_Action_Intermediate.json")
        flt_p = os.path.join(world_dir, "Global_Action_LongTerm.json")
        if os.path.exists(fst_p) and os.path.exists(fint_p) and os.path.exists(flt_p):
            try:
                with open(fst_p, 'r', encoding='utf-8') as f:
                    act["short_term"] = json.load(f).get("short_term", [])
                with open(fint_p, 'r', encoding='utf-8') as f:
                    act["intermediate_chunks"] = json.load(f).get("intermediate_chunks", [])
                with open(flt_p, 'r', encoding='utf-8') as f:
                    act["long_term_summary"] = json.load(f).get("long_term_summary", "")
                loaded = True
                save_action_log(world_id, act)
            except Exception as e:
                print(f"[AI CORE ERROR] Error reading action files: {e}")
        else:
            legacy_p = os.path.join(world_dir, "Global_Action_History.json")
            if not os.path.exists(legacy_p):
                legacy_p = os.path.join(world_dir, "ai_actions.json")
            if os.path.exists(legacy_p):
                try:
                    with open(legacy_p, 'r', encoding='utf-8') as f:
                        data = json.load(f)
                        act["long_term_summary"] = data.get("long_term_summary", "")
                        act["intermediate_chunks"] = data.get("intermediate_chunks", [])
                        act["short_term"] = data.get("short_term", [])
                    loaded = True
                    print(f"[AI CORE HUB] Fallback loaded ActionLog from legacy JSON for world '{world_id}'")
                    save_action_log(world_id, act)
                except Exception as e:
                    print(f"[AI CORE ERROR] Error reading legacy action file: {e}")
    return act

def save_quest_log(world_id, ql):
    # Sanitize before saving to SQLite
    clean_short = [clean_utf8_to_ansi(e) for e in ql.get("short_term", [])]
    clean_intermediate = [clean_utf8_to_ansi(e) for e in ql.get("intermediate_chunks", [])]
    clean_longterm = clean_utf8_to_ansi(ql.get("long_term_summary", ""))
    
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = """INSERT OR REPLACE INTO quest_logs 
                 (world_id, long_term_summary, intermediate_chunks, short_term) 
                 VALUES (?, ?, ?, ?);"""
        try:
            with memory_write_lock:
                cursor.execute(sql, (
                    world_id,
                    clean_longterm,
                    json.dumps(clean_intermediate),
                    json.dumps(clean_short)
                ))
                db.commit()
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to save QuestLog to SQLite: {e}")
        db.close()

def compress_quest_log(api_key, model_name, world_id, quest_log):
    """No AI summaries: past journal entries move to the permanent verbatim log, the newest 40 stay."""
    journal = [e for e in quest_log.get("short_term", []) if str(e).startswith("Journal:")]
    if len(journal) >= 40:
        for e in journal[:-40]:
            heard_memory.remember(world_id, "quest_journal", "said", "Journal", str(e), kind="journal")
        drop = set(journal[:-40])
        quest_log["short_term"] = [e for e in quest_log["short_term"] if e not in drop]
    quest_log["intermediate_chunks"] = []

def load_quest_log(world_id):
    """No AI summaries: stored long-term summaries and chunks are never loaded (and the next save clears them)."""
    data = _load_quest_log_with_summaries(world_id)
    data["long_term_summary"] = ""
    data["intermediate_chunks"] = []
    return data


def _load_quest_log_with_summaries(world_id):
    loaded = False
    ql = {
        "long_term_summary": "",
        "intermediate_chunks": [],
        "short_term": []
    }
    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        sql = "SELECT long_term_summary, intermediate_chunks, short_term FROM quest_logs WHERE world_id = ? LIMIT 1;"
        try:
            cursor.execute(sql, (world_id,))
            row = cursor.fetchone()
            if row:
                ql["long_term_summary"] = row[0] or ""
                ql["intermediate_chunks"] = json.loads(row[1]) if row[1] else []
                ql["short_term"] = json.loads(row[2]) if row[2] else []
                loaded = True
        except Exception as e:
            print(f"[AI SQLITE ERROR] Failed to load QuestLog: {e}")
        db.close()
        
    if not loaded:
        world_dir = get_world_dir(world_id)
        fst_p = os.path.join(world_dir, "Quest_ShortTerm.json")
        fint_p = os.path.join(world_dir, "Quest_Intermediate.json")
        flt_p = os.path.join(world_dir, "Quest_LongTerm.json")
        if os.path.exists(fst_p) and os.path.exists(fint_p) and os.path.exists(flt_p):
            try:
                with open(fst_p, 'r', encoding='utf-8') as f:
                    ql["short_term"] = json.load(f).get("short_term", [])
                with open(fint_p, 'r', encoding='utf-8') as f:
                    ql["intermediate_chunks"] = json.load(f).get("intermediate_chunks", [])
                with open(flt_p, 'r', encoding='utf-8') as f:
                    ql["long_term_summary"] = json.load(f).get("long_term_summary", "")
                loaded = True
                save_quest_log(world_id, ql)
            except Exception as e:
                print(f"[AI CORE ERROR] Error reading quest files: {e}")
    return ql

def _format_factions_list(factions):
    """Format faction entries (OpenMW/MWSE dicts or legacy strings) into clean display text."""
    if not factions:
        return "None"
    if isinstance(factions, str):
        clean = factions.strip()
        return clean if clean and clean.lower() not in ("none", "null") else "None"
    if not isinstance(factions, (list, tuple)):
        return "None"
    parts = []
    for item in factions:
        if isinstance(item, dict):
            fname = str(item.get("name") or item.get("id") or "").strip()
            if not fname:
                continue
            rname = str(item.get("rank_name") or "").strip()
            rank_num = item.get("rank")
            if rname:
                parts.append(f"{fname} ({rname})")
            elif rank_num is not None and str(rank_num).strip() not in ("", "0"):
                parts.append(f"{fname} (Rank {rank_num})")
            else:
                parts.append(fname)
        elif item is not None:
            text = str(item).strip()
            if text and text.lower() not in ("none", "null"):
                parts.append(text)
    return ", ".join(parts) if parts else "None"


def load_player_status_from_env_json(world_id):
    path = os.path.join(get_world_dir(world_id), "environment.json")
    if not os.path.exists(path):
        return "the player", _race_or_missing("", "player: no environment.json data"), _field_or_missing("", "gender", "player: no environment.json data"), _field_or_missing("", "class", "player: no environment.json data"), "None"
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            player = data.get("player", {})
            name = player.get("name") or "the player"
            race = _race_or_missing(player.get("race"), "player line904")
            gender = _field_or_missing(player.get("gender"), "gender", "player line914")
            class_name = _field_or_missing(player.get("class"), "class", "player line915")
            faction_str = _format_factions_list(player.get("factions", []))
            return name, race, gender, class_name, faction_str
    except Exception as e:
        print(f"[ERROR] load_player_status_from_env_json error: {e}")
        return "the player", _race_or_missing("", "player: no environment.json data"), _field_or_missing("", "gender", "player: no environment.json data"), _field_or_missing("", "class", "player: no environment.json data"), "None"


def _append_organic_quest_context(ss, world_id):
    db = open_db(world_id)
    if not db:
        return
    try:
        rows = db.execute(
            """SELECT title, giver_npc_id, status, faction_id, location, stakes
               FROM custom_quests
              WHERE world_id = ? AND status NOT IN ('completed', 'failed')
              ORDER BY created_at DESC LIMIT 8""",
            (world_id,),
        ).fetchall()
        if not rows:
            return
        ss.append("\n### Organic Narrative Pressures (tracked, not engine actions)")
        for title, giver, status, faction, location, stakes in rows:
            tags = [str(status or "offered")]
            if faction:
                tags.append(f"faction={faction}")
            if location:
                tags.append(f"location={location}")
            if stakes:
                tags.append(f"stakes={stakes}")
            ss.append(f"- {title} (giver: {giver or 'unknown'}; {', '.join(tags)})")
    except Exception as exc:
        print(f"[AI CORE WARNING] Failed to read organic quest seeds: {exc}")
    finally:
        db.close()


def _append_background_vision_context(ss, world_dir):
    # A prior idle-time summary may enrich non-chat work. Never expose even a
    # stale vision result while an active conversation is in flight.
    if _vision_gate.context_for_chat() is None:
        return
    path = os.path.join(world_dir, "background_vision.json")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as vf:
            observation = json.load(vf)
        ss.append("\n### Idle Background Vision Summary")
        ss.append(f"- **Observed cell**: {observation.get('cell', 'unknown cell')}")
        if observation.get("summary"):
            ss.append(f"- **Summary**: {observation.get('summary')}")
        if observation.get("entities"):
            ss.append(f"- **Recognized entities**: {', '.join(str(item) for item in observation['entities'])}")
        if observation.get("confidence") is not None:
            ss.append(f"- **Confidence**: {observation.get('confidence')}")
    except Exception:
        return


def format_environment_context(world_id):
    world_dir = get_world_dir(world_id)
    path = os.path.join(world_dir, "environment.json")
    if not os.path.exists(path):
        return ""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        print(f"[ERROR] format_environment_context error reading JSON: {e}")
        return ""
        
    cell = data.get("active_cell", "unknown cell")
    player = data.get("player", {}) or {}

    name = player.get("name", "Unknown")
    race = player.get("race", "Unknown")
    gender = player.get("gender", "Unknown")
    class_name = player.get("class", "Unknown")
    level = player.get("level", 1)
    
    health = player.get("health", {})
    magicka = player.get("magicka", {})
    fatigue = player.get("fatigue", {})
    hp_cur, hp_base = health.get("current", 0), health.get("base", 0)
    mp_cur, mp_base = magicka.get("current", 0), magicka.get("base", 0)
    fp_cur, fp_base = fatigue.get("current", 0), fatigue.get("base", 0)
    
    attributes = player.get("attributes") or {}
    skills = player.get("skills") or {}
    bounty = player.get("bounty", 0)
    reputation = player.get("reputation", 0)
    is_sneaking = bool(player.get("is_sneaking"))
    weather = data.get("weather") or player.get("weather")
    game_time = data.get("game_time") or player.get("game_time")

    faction_str = _format_factions_list(player.get("factions", []))

    eq_gear = player.get("equipped_gear") or []
    inv = player.get("inventory") or []

    ss = []
    ss.append("### Player Status & Stats")
    ss.append(f"- **Name**: {name} | **Race**: {race} | **Gender**: {gender} | **Level**: {level}")
    ss.append(f"- **Class**: {class_name}")
    ss.append(f"- **Vitals**: Health {hp_cur}/{hp_base} | Magicka {mp_cur}/{mp_base} | Fatigue {fp_cur}/{fp_base}")
    if is_sneaking:
        ss.append("- **Posture**: Sneaking / crouching")
    if game_time or weather:
        tw_parts = []
        if game_time and str(game_time).lower() != "unknown":
            tw_parts.append(f"Time: {game_time}")
        if weather and str(weather).lower() != "unknown":
            tw_parts.append(f"Weather: {weather}")
        if tw_parts:
            ss.append(f"- **World Conditions**: {' | '.join(tw_parts)}")
    
    if attributes:
        attr_parts = [f"{k}: {v}" for k, v in attributes.items()]
        ss.append(f"- **Attributes**: {', '.join(attr_parts)}")
    
    ss.append(f"- **Bounty**: {bounty} septims | **Reputation**: {reputation}")
    
    if faction_str != "None":
        ss.append(f"- **Factions**: {faction_str}")
        

    if skills:
        skill_parts = [f"{k}: {v}" for k, v in skills.items()]
        ss.append(f"- **Skills**: {', '.join(skill_parts)}")
        
    ss.append("\n### Equipped Gear")
    if eq_gear:
        for item in eq_gear:
            if isinstance(item, dict):
                item_name = item.get("name", "Unnamed")
                item_id = item.get("id")
                gear_str = f"- {item_name}"
                if item_id:
                    gear_str += f" (ID: {item_id})"
                ss.append(gear_str)
            else:
                ss.append(f"- {item}")
    else:
        ss.append("- None")
        
    ss.append("\n### Player Inventory")
    if inv:
        for item in inv:
            if isinstance(item, dict):
                item_name = item.get("name", "Unnamed")
                item_id = item.get("id")
                count = item.get("count", 1)
                inv_str = f"- {item_name} x{count}"
                if item_id:
                    inv_str += f" (ID: {item_id})"
                ss.append(inv_str)
            else:
                ss.append(f"- {item}")
    else:
        ss.append("- Empty")
        
    target = data.get("target")
    if target and target != "null" and isinstance(target, dict):
        t_id = target.get("id")
        if t_id and t_id != "null":
            t_name = target.get("name", "Unknown")
            t_type = target.get("type", "NPC")
            t_race = target.get("race", "Unknown")
            t_gender = target.get("gender", "Unknown")
            t_class = target.get("class", "Unknown")
            t_level = target.get("level", 1)
            t_inv = target.get("inventory") or []
            t_faction = _format_factions_list(target.get("factions") or target.get("faction"))
            t_disp = target.get("disposition")
            t_hp = target.get("health") if isinstance(target.get("health"), dict) else None
            t_mp = target.get("magicka") if isinstance(target.get("magicka"), dict) else None
            t_fp = target.get("fatigue") if isinstance(target.get("fatigue"), dict) else None
            
            t_attitude = "Friendly / Warm & Receptive"
            if t_disp is not None:
                try:
                    disp = int(t_disp)
                    if disp <= 20: t_attitude = "Hostile / Despises you"
                    elif disp < 50: t_attitude = "Guarded / Cautious"
                    elif disp <= 74: t_attitude = "Friendly / Warm & Receptive"
                    elif disp <= 89: t_attitude = "Very Warm / Fond & Highly Helpful"
                    else: t_attitude = "Adoring / Deeply Affectionate & Devoted"
                except ValueError:
                    pass
                    
            ss.append("\n### Target Status & Stats")
            ss.append(f"- **Name**: {t_name} | **Type**: {t_type} | **Race**: {t_race} | **Gender**: {t_gender}")
            ss.append(f"- **Class**: {t_class} | **Level**: {t_level}")
            if t_hp or t_mp or t_fp:
                th_cur = (t_hp or {}).get("current", 0)
                th_base = (t_hp or {}).get("base", (t_hp or {}).get("max", 0))
                tm_cur = (t_mp or {}).get("current", 0)
                tm_base = (t_mp or {}).get("base", (t_mp or {}).get("max", 0))
                tf_cur = (t_fp or {}).get("current", 0)
                tf_base = (t_fp or {}).get("base", (t_fp or {}).get("max", 0))
                ss.append(f"- **Target Vitals**: Health {th_cur}/{th_base} | Magicka {tm_cur}/{tm_base} | Fatigue {tf_cur}/{tf_base}")
            if t_disp is not None:
                ss.append(f"- **Disposition**: {t_disp} ({t_attitude})")
            if t_faction and t_faction not in ("None", "null"):
                ss.append(f"- **Faction**: {t_faction}")
                
            ss.append("\n### Target Inventory")
            if t_inv:
                for item in t_inv:
                    if isinstance(item, dict):
                        item_name = item.get("name", "Unnamed")
                        item_id = item.get("id")
                        count = item.get("count", 1)
                        t_inv_str = f"- {item_name} x{count}"
                        if item_id:
                            t_inv_str += f" (ID: {item_id})"
                        ss.append(t_inv_str)
            else:
                ss.append("- Empty")
                
    nearby = data.get("nearby_entities", [])
    corpses = [e for e in nearby if "Corpse" in e.get("type", "") or "Dead" in e.get("type", "")]
    if corpses:
        ss.append("\n### DEAD BODIES & CORPSES PRESENT IN CELL")
        for c in corpses:
            c_name = c.get("name", "Unnamed Corpse")
            c_dist = c.get("distance", 9999)
            ss.append(f"- **DEAD BODY / CORPSE**: {c_name} (Type: {c.get('type')}, Distance: {c_dist} units)")

    ss.append("\n### Surrounding Cell Contents")
    ss.append(f"- **Active Cell**: {cell}")
    if nearby:
        ss.append("| Type | ID | Name | Proximity / Distance |")
        ss.append("| --- | --- | --- | --- |")
        grouped_clutter = {}
        for ent in nearby:
            e_type = ent.get("type", "Other")
            e_id = ent.get("id", "Unknown")
            e_name = ent.get("name", "Unnamed")
            dist = ent.get("distance", 9999)
            spatial_depth = ent.get("spatial_depth") or ent.get("proximity") or ""
            
            is_actor_or_key = any(k in e_type for k in ["NPC", "Creature", "Container", "Door", "Corpse", "Dead"])
            if is_actor_or_key:
                prox_tag = f"{spatial_depth.upper() or 'VICINITY'} ({dist} units)"
                ss.append(f"| {e_type} | {e_id} | {e_name} | {prox_tag} |")
            else:
                key = (e_type, e_id, e_name)
                if key not in grouped_clutter:
                    grouped_clutter[key] = {"count": 1, "min_dist": dist, "max_dist": dist, "depth": spatial_depth}
                else:
                    grouped_clutter[key]["count"] += 1
                    grouped_clutter[key]["min_dist"] = min(grouped_clutter[key]["min_dist"], dist)
                    grouped_clutter[key]["max_dist"] = max(grouped_clutter[key]["max_dist"], dist)
                    
        for (g_type, g_id, g_name), g_info in grouped_clutter.items():
            cnt = g_info["count"]
            d_min, d_max = g_info["min_dist"], g_info["max_dist"]
            dist_str = f"{d_min} units" if d_min == d_max else f"{d_min}-{d_max} units"
            name_display = f"{g_name} (x{cnt})" if cnt > 1 else g_name
            prox_tag = f"{(g_info['depth'] or 'vicinity').upper()} ({dist_str})"
            ss.append(f"| {g_type} | {g_id} | {name_display} | {prox_tag} |")
    else:
        ss.append("- No surrounding entities detected in cell.")

    _append_organic_quest_context(ss, world_id)
    _append_background_vision_context(ss, world_dir)
        
    return "\n".join(ss)

def tokenize(text):
    if not text:
        return []
    words = re.findall(r'\b\w{3,}\b', text.lower())
    stop_words = {'the', 'and', 'you', 'was', 'for', 'with', 'that', 'this', 'from', 'they', 'have'}
    return [w for w in words if w not in stop_words]

def search_game_database(world_id, prompt):
    keywords = tokenize(prompt)[:30]  # Cap to prevent SQLite expression tree overflow
    if not keywords:
        return []
    db = open_db(world_id)
    if not db:
        return []
    
    cursor = db.cursor()
    query_parts = []
    params = []
    for kw in keywords:
        query_parts.append("name LIKE ?")
        params.append(f"%{kw}%")
        
    if not query_parts:
        db.close()
        return []
        
    sql = "SELECT name, id, type FROM game_database WHERE " + " OR ".join(query_parts) + " LIMIT 50"
    try:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    except Exception as e:
        print(f"[AI RAG ERROR] Game DB SQL error: {e}")
        db.close()
        return []
        
    ranked = []
    for name, entity_id, entity_type in rows:
        tokens = tokenize(name)
        score = sum(1 for kw in keywords if kw in tokens)
        if score > 0:
            ranked.append(((entity_type, name, entity_id), score))
            
    ranked.sort(key=lambda x: x[1], reverse=True)
    results = []
    for (entity_type, name, entity_id), score in ranked[:5]:
        results.append(f"{entity_type}: \"{name}\" (ID: {entity_id})")
    db.close()
    return results

def search_custom_lore(world_id, prompt):
    keywords = tokenize(prompt)[:30]  # Cap to prevent SQLite expression tree overflow
    if not keywords:
        return []
    db = open_db(world_id)
    if not db:
        return []
        
    cursor = db.cursor()
    query_parts = []
    params = []
    for kw in keywords:
        query_parts.append("name LIKE ? OR lore LIKE ?")
        params.extend([f"%{kw}%", f"%{kw}%"])
        
    if not query_parts:
        db.close()
        return []
        
    sql = "SELECT name, lore FROM custom_lore WHERE " + " OR ".join(query_parts) + " LIMIT 50"
    try:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    except Exception as e:
        print(f"[AI RAG ERROR] Custom lore SQL error: {e}")
        db.close()
        return []
        
    ranked = []
    for name, lore in rows:
        tokens = tokenize(name) + tokenize(lore)
        score = sum(1 for kw in keywords if kw in tokens)
        if score > 0:
            ranked.append(((name, lore), score))
            
    ranked.sort(key=lambda x: x[1], reverse=True)
    results = []
    for (name, lore), score in ranked[:5]:
        results.append(f"{name}: {lore}")
    db.close()
    return results

def retrieve_relevant_narrative(prompt, permanent_entries, top_n=3):
    prompt_tokens = tokenize(prompt)
    if not prompt_tokens or not permanent_entries:
        return []
    ranked = []
    for entry in permanent_entries:
        entry_tokens = tokenize(entry)
        score = sum(1 for pt in prompt_tokens if pt in entry_tokens)
        if score > 0:
            ranked.append((entry, score))
    if not ranked:
        return []
    ranked.sort(key=lambda x: x[1], reverse=True)
    res = []
    for entry, score in ranked[:top_n]:
        res.append(entry)
    return res

def _turn_knowledge_lines(world_id, prompt, narrator_mem, npc_mem, npc_id):
    """Scope retrieval before final NPC or narrator provider request assembly."""
    return dialogue_context.retrieve_turn_knowledge(
        world_id, prompt, narrator_mem, npc_mem, npc_id,
        retrieve=retrieve_relevant_narrative, recall=heard_memory.recall,
        search_db=search_game_database, search_custom=search_custom_lore,
    )


def _feed_player_turn(request_data, prompt, npc_name, greeting):
    """The player's side of a conversation turn, as the console shows it."""
    player = str((request_data.get("player_data") or {}).get("name") or request_data.get("player_name") or "You")
    text = " ".join(str(prompt or "").split())
    if text.startswith("[TRADE RECEIPT] "):
        console.feed(text.removeprefix("[TRADE RECEIPT] ").replace("This NPC", npc_name).replace("this NPC", npc_name).replace("The player", player) + ".", "quiet")
    elif greeting:
        console.feed(f"{player} approaches {npc_name}.", "quiet")
    elif text.startswith("The player "):  # the game's notice of an item exchange
        for mine, theirs in ((" to you", f" to {npc_name}"), (" from you", f" from {npc_name}"), (" by you", f" by {npc_name}")):
            text = text.replace(mine, theirs)
        console.feed(player + text[len("The player"):], "quiet")
    else:
        console.feed(f"{player}: {text}", "player")

def _dialogue_observation(request_data, *, allow_saved_context=False):
    """This request's scene in the canonical shape both engine adapters share."""
    enriched = dict(request_data) if isinstance(request_data, dict) else {}
    # Hydrate missing player/nearby/world fields from persisted environment.json so
    # partial or legacy callers never send a blind scene to the model.
    if allow_saved_context and not enriched.get("player_data") and not enriched.get("player"):
        world_id = sanitize_world_id(enriched.get("world_id", "default"))
        env_path = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_path):
            try:
                with open(env_path, "r", encoding="utf-8") as ef:
                    saved = json.load(ef)
                if isinstance(saved, dict):
                    if saved.get("player"):
                        enriched["player"] = saved["player"]
                    if not enriched.get("nearby_entities") and saved.get("nearby_entities"):
                        enriched["nearby_entities"] = saved["nearby_entities"]
                    if not enriched.get("active_cell") and saved.get("active_cell"):
                        enriched["active_cell"] = saved["active_cell"]
                    if not enriched.get("weather") and saved.get("weather"):
                        enriched["weather"] = saved["weather"]
                    if not enriched.get("game_time") and saved.get("game_time"):
                        enriched["game_time"] = saved["game_time"]
            except Exception:
                pass
    return normalize_observation(
        enriched,
        engine=str(enriched.get("engine") or enriched.get("source") or "unknown"),
        adapter="dialogue_context",
    )["observations"]

def extract_json_from_text(text):
    if not text:
        return None
    clean = text.strip()
    try:
        return json.loads(clean)
    except Exception:
        pass
    md_match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', clean, re.IGNORECASE)
    if md_match:
        try:
            return json.loads(md_match.group(1).strip())
        except Exception:
            pass
    first_brace = clean.find('{')
    last_brace = clean.rfind('}')
    if first_brace != -1 and last_brace > first_brace:
        try:
            return json.loads(clean[first_brace:last_brace + 1])
        except Exception:
            pass
    first_brack = clean.find('[')
    last_brack = clean.rfind(']')
    if first_brack != -1 and last_brack > first_brack:
        try:
            return json.loads(clean[first_brack:last_brack + 1])
        except Exception:
            pass

    # OpenMW timestamp line-wrap and key quote repair fallback
    try:
        repaired = re.sub(r'\"?([a-zA-Z0-9_]+)\"?\s*:\s*\[\d{2}:\d{2}:\d{2}\.\d{3}\s*[\*\w]?\]\s*(-?\d+)', r'"\1": \2', clean)
        repaired = re.sub(r'\[\d{2}:\d{2}:\d{2}\.\d{3}\s*[\*\w]?\]', '', repaired)
        fb = repaired.find('{')
        lb = repaired.rfind('}')
        if fb != -1 and lb > fb:
            return json.loads(repaired[fb:lb + 1])
    except Exception:
        pass

    return None





def call_openai_compatible_api(endpoint_url, api_key, model, system_instruction, conversation_history, max_tokens=600, headers_extra=None, response_mime_type=None, should_stop=None, on_sentence=None, on_line=None):
    """Delegate OpenAI-compatible chat completion to `sentient_core.llm_client`."""
    return llm_client.call_openai_compatible_api(
        endpoint_url,
        api_key,
        model,
        system_instruction,
        conversation_history,
        max_tokens=max_tokens,
        headers_extra=headers_extra,
        response_mime_type=response_mime_type,
        should_stop=should_stop,
        on_sentence=on_sentence,
        on_line=on_line,
        wait_for_local_llm=wait_for_autostarted_local_llm,
    )


def call_gemini_api(api_key, model, system_instruction, conversation_history, max_tokens=600, fallback_model="gemini-2.5-flash-lite", response_mime_type=None, should_stop=None, on_sentence=None, on_line=None, response_schema=None, ide_dialogue=False, single_attempt=False):
    """Route a model completion through `sentient_core.llm_client` (local-first default)."""
    # AI_REPLY_LANGUAGE: ask for spoken text in the player's language (no-op for English).
    lang_note = gameplay.language_instruction()
    if lang_note:
        system_instruction = f"{system_instruction or ''}{lang_note}"
    started = time.perf_counter()
    reply = llm_client.call_llm(
        api_key,
        model,
        system_instruction,
        conversation_history,
        config=LLM_CONFIG,
        max_tokens=max_tokens,
        fallback_model=fallback_model,
        response_mime_type=response_mime_type,
        response_schema=response_schema,
        should_stop=should_stop,
        on_sentence=on_sentence,
        on_line=on_line,
        wait_for_local_llm=wait_for_autostarted_local_llm,
        single_attempt=single_attempt,
    )
    return reply


def call_gemini_single_prompt(api_key, model, prompt, max_tokens=400, system_instruction="You are the Morrowind Master Mind chronicler, maintaining strict lore accuracy, dry authentic Third Era wit, and campaign chronicle consistency.", response_mime_type=None, should_stop=None, single_attempt=False):
    history = [{"role": "user", "text": prompt}]
    return call_gemini_api(api_key, model, system_instruction, history, max_tokens=max_tokens, response_mime_type=response_mime_type, should_stop=should_stop, single_attempt=single_attempt)

def clean_utf8_to_ansi(text):
    if not text:
        return ""
    replacements = {
        "\u2019": "'",
        "\u2018": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2014": " - ",
        "\u2013": "-",
        "\u2026": "...",
    }
    for k, v in replacements.items():
        text = text.replace(k, v)
    if gameplay.is_english():
        return text.encode('ascii', errors='ignore').decode('ascii')
    # AI_REPLY_LANGUAGE is not English: keep letters of every script (Cyrillic, accented Latin, Greek...)
    # and drop only emoji/symbol blocks that the game fonts cannot draw.
    return "".join(ch for ch in text if ord(ch) < 0x2000 or ch in "№")

def strip_memory_markdown(text):
    """Strip markdown formatting from a memory entry so it stores as clean readable text."""
    if not text:
        return text
    import re
    # Remove horizontal rules
    text = re.sub(r'\n\s*\*{3,}\s*\n', '\n', text)
    text = re.sub(r'\n\s*-{3,}\s*\n', '\n', text)
    # Remove markdown headers (## Header, ### Header etc.)
    text = re.sub(r'^#{1,6}\s+', '', text, flags=re.MULTILINE)
    # Remove bold/italic markers (**text** -> text, *text* -> text)
    text = re.sub(r'\*{2,3}(.*?)\*{2,3}', r'\1', text)
    text = re.sub(r'\*(.*?)\*', r'\1', text)
    # Remove leading bullet dashes that are part of markdown lists
    text = re.sub(r'^\*\s+', '', text, flags=re.MULTILINE)
    # Collapse excessive blank lines to a single newline
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

def load_target_stats_from_env(world_id, target_id):
    world_dir = get_world_dir(world_id)
    path = os.path.join(world_dir, "environment.json")
    if not os.path.exists(path):
        return None
    try:
        target_low = str(target_id or "").strip().lower()
        target_base = target_low.split("#", 1)[0]
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
            target = data.get("target")
            if target and target != "null" and isinstance(target, dict):
                t_id = str(target.get("id") or "").strip().lower()
                t_inst = str(target.get("instance_id") or "").strip().lower()
                t_key = f"{t_id}#{t_inst}" if (t_id and t_inst and "#" not in t_id) else t_id
                if t_id and (t_key == target_low or t_id == target_low or t_id == target_base):
                    return target
    except Exception as e:
        print(f"[ERROR] load_target_stats_from_env error: {e}")
    return None

def _game_data_bio(raw_id, name, *, race="", role="", faction="", entity_type="NPC", canon=None):
    """Use record facts, not inferred personality, for a model-free biography."""
    canon = canon or {}
    profile = _world_call("bio_record_profile", lambda: _world.engine().adapter.record_profile(raw_id))
    home, record_role, record_factions = profile or ("", "", ())
    def known(value):
        text = str(value or "").strip()
        return text if text.casefold() not in {"", "none", "unknown", "n/a", "null"} else ""
    race = known(canon.get("race")) or known(race)
    role = known(record_role) or known(canon.get("class")) or known(role)
    home = known(home) or known(canon.get("residence")) or known(canon.get("cell"))
    raw_factions = [record_factions] if isinstance(record_factions, str) else (record_factions or ())
    factions = []
    for value in (faction, canon.get("faction"), *raw_factions):
        clean = known(value)
        if clean and clean.casefold() not in {x.casefold() for x in factions}:
            factions.append(clean)
    facts = [f"Name: {known(name) or raw_id}", f"Type: {entity_type}"]
    if race:
        facts.append(f"Race or creature type: {race}")
    if role:
        facts.append(f"Role: {role}")
    if factions:
        facts.append(f"Faction: {', '.join(factions)}")
    if home:
        facts.append(f"Recorded home or post: {home}")
    summary = "; ".join(facts) + "."
    if known(canon.get("home_details")):
        summary += " " + known(canon["home_details"])
    return summary, "No personal goal is recorded."


def get_or_create_personality(api_key, model_name, world_id, npc_id, npc_name, entity_type):
    if npc_id == "Narrator" or npc_id == "Eavesdrop_Session":
        return None, None
        
    db = open_db(world_id)
    if not db:
        return None, None
        
    cursor = db.cursor()
    try:
        # Discovery seeds an uninitialized baseline before the player can
        # speak. Return that baseline immediately; the batch worker upgrades
        # it asynchronously instead of starting a one-off LLM bio generation
        # inside an active conversation.
        cursor.execute(
            "SELECT personality_summary, long_term_goals, initialized FROM character_personality WHERE npc_id = ? AND world_id = ? LIMIT 1",
            (npc_id, world_id),
        )
        row = cursor.fetchone()
        if row:
            summary, goals = row[0] or "", row[1] or ""
            canon_entry = prompt_generator.get_canonical_npc_lore(npc_id, npc_name)
            if canon_entry and any(bad in summary.lower() for bad in ["begging", "mud hut", "leave this dreadful", "awaiting a vessel", "dirt-farming"]):
                print(f"[AI CORE HEAL] Self-healing corrupted canonical personality for '{npc_name}' in SQLite...")
                summary = canon_entry["home_details"]
                goals = f"Maintain home at {canon_entry['residence']}, conduct daily affairs, and preserve standards."
                cursor.execute("UPDATE character_personality SET personality_summary = ?, long_term_goals = ? WHERE world_id = ? AND npc_id = ?",
                               (summary, goals, world_id, npc_id))
                db.commit()
            db.close()
            return summary, goals
    except Exception as e:
        print(f"[AI CORE ERROR] Failed to query personality from DB: {e}")
        db.close()
        return None, None
        
    db.close()
    
    target_stats = load_target_stats_from_env(world_id, npc_id) or {}
    t_name = target_stats.get('name', npc_name)
    t_type = target_stats.get('type', entity_type)
    t_race = target_stats.get('race', '' if LLM_CONFIG.get("game_data_bios") else 'Dunmer')
    t_gender = target_stats.get('gender', 'Unknown')
    t_class = target_stats.get('class', 'citizen')
    t_level = target_stats.get('level', 1)
    t_faction = target_stats.get('faction', 'None')
    t_disp = target_stats.get('disposition')
    t_cell = target_stats.get('cell') or "Seyda Neen"

    canon_entry = prompt_generator.get_canonical_npc_lore(str(npc_id or "").split("#", 1)[0], npc_name)
    if LLM_CONFIG.get("game_data_bios"):
        personality_summary, long_term_goals = _game_data_bio(
            str(npc_id or "").split("#", 1)[0], t_name,
            race=t_race, role=t_class, faction=t_faction, entity_type=t_type or entity_type,
            canon=canon_entry,
        )
        init_flag = 1
    elif canon_entry:
        personality_summary = str(
            canon_entry.get("home_details")
            or f"Established resident of {canon_entry.get('cell', t_cell)}."
        )
        long_term_goals = (
            f"Maintain home at {canon_entry.get('residence', t_cell)} "
            f"and conduct daily affairs in {canon_entry.get('cell', t_cell)}."
        )
        init_flag = 1
    else:
        personality_summary, long_term_goals = dialogue_context.build_baseline_personality(
            t_name,
            race=_race_or_missing(t_race, "t_race line1573"),
            class_name=str(t_class or "citizen"),
            faction=str(t_faction or ""),
            cell=str(t_cell or "Vvardenfell"),
            entity_type=str(t_type or entity_type or "NPC"),
        )
        init_flag = 0

    db = open_db(world_id)
    if db:
        cursor = db.cursor()
        try:
            cursor.execute("""INSERT OR REPLACE INTO character_personality 
                             (world_id, npc_id, personality_summary, long_term_goals, initialized) 
                             VALUES (?, ?, ?, ?, ?)""", 
                           (world_id, npc_id, personality_summary, long_term_goals, init_flag))
            db.commit()
            print(f"[AI CORE HUB] Seeded instant role-grounded personality for '{npc_name}' ({t_race} {t_class}).")
        except Exception as ex:
            print(f"[AI CORE ERROR] Failed to save initial personality to SQLite: {ex}")
        db.close()

    return personality_summary, long_term_goals

# ==============================================================================
# BATCH DISCOVERY PRE-GENERATION & INTERACTIVE PRIORITY SYSTEM
# ==============================================================================
active_interactive_lock = threading.Lock()
active_interactive_count = 0
last_interactive_end = 0.0  # time.monotonic() when the last conversation request finished

# Background model calls wait this long after the player's last conversation request. The
# local model server keeps one conversation in its cache, so a background call between
# turns would make the player's next line re-read the whole conversation.
CONVERSATION_QUIET_SECONDS = 20.0

def begin_interactive_request():
    global active_interactive_count
    with active_interactive_lock:
        active_interactive_count += 1

def end_interactive_request():
    global active_interactive_count, last_interactive_end
    with active_interactive_lock:
        active_interactive_count = max(0, active_interactive_count - 1)
        last_interactive_end = time.monotonic()

def background_should_wait():
    """True while the player is in a conversation or spoke in the last
    CONVERSATION_QUIET_SECONDS, so background model calls never delay their reply."""
    with active_interactive_lock:
        return active_interactive_count > 0 or time.monotonic() - last_interactive_end < CONVERSATION_QUIET_SECONDS

_radiant_lock = threading.Lock()
_cloud_scene_cell = {}  # latest game pose key, by save ID
_AMBIENT_BARK_COOLDOWN_SECONDS = 120.0
_ambient_bark_last = {}  # (world_id, npc_id.lower()) -> time.monotonic()
_ambient_bark_lock = threading.Lock()

# 3-Tier Eavesdrop Memory: remember which NPCs had live LOS + detection of the player
# in the current cell within the last 180s (cleared on load/quickload/fork).
_RECENT_SIGHTING_WINDOW_SECONDS = 180.0
_recent_player_sightings = {}  # (world_id, npc_key_lower) -> dict
_recent_sightings_lock = threading.Lock()


def clear_recent_player_sightings(world_id=None):
    """Clear recent player sightings for one world (or all worlds when world_id is None)."""
    with _recent_sightings_lock:
        if world_id is None:
            _recent_player_sightings.clear()
            return
        w_str = str(world_id or "").strip()
        for key in [k for k in _recent_player_sightings if k[0] == w_str]:
            _recent_player_sightings.pop(key, None)


def _infer_actor_race(entity_id, raw_name="", race="", entity_type="NPC", creature_type=""):
    """Return a clean Tamrielic race or creature subtype ('ghost'/'undead'/'robot'/'daedra'/'creature')."""
    etype_low = str(entity_type or "NPC").strip().lower()
    raw_race = str(race or "").strip()
    raw_race_low = raw_race.lower()
    if "creature" in etype_low:
        if raw_race_low in ("ghost", "undead", "robot", "construct", "automaton", "daedra"):
            return raw_race_low
        try:
            from sentient_core import name_generator as _ng
            return _ng.classify_creature_category(f"{entity_id or ''} {raw_name or ''}", creature_type=str(creature_type or ""))
        except Exception as e:
            print(f"[RACE ERROR] creature classify failed for {entity_id or raw_name}: {e}")
            return "creature"
    if raw_race and raw_race_low not in ("unknown", "none", "null", "creature", "npc"):
        return raw_race

    probe = f"{entity_id or ''} {raw_name or ''}".lower()
    if any(tok in probe for tok in ("imperial", "legion", "census", "blades")):
        return "Imperial"
    if any(tok in probe for tok in ("ordinator", "indoril", "hlaalu", "redoran", "telvanni", "buoyant", "armiger", "ashlander", "dunmer", "dark elf", "dreamer", "sleeper", "morag tong")):
        return "Dunmer"
    if "nord" in probe:
        return "Nord"
    if "breton" in probe:
        return "Breton"
    if "redguard" in probe:
        return "Redguard"
    if "altmer" in probe or "high elf" in probe:
        return "Altmer"
    if "bosmer" in probe or "wood elf" in probe:
        return "Bosmer"
    if "orsimer" in probe or re.search(r"\borc\b", probe):
        return "Orc"
    if "khajiit" in probe:
        return "Khajiit"
    if "argonian" in probe:
        return "Argonian"
    return _race_or_missing("", f"actor {entity_id or raw_name}: no live race and no known record")


def _is_generic_actor_identity(entity_id, raw_name="", entity_type="", creature_type=""):
    try:
        from sentient_core import name_generator as _ng
        return bool(
            _ng.is_generic_actor_name(
                str(raw_name or entity_id or ""),
                entity_type=str(entity_type or ""),
                creature_type=str(creature_type or ""),
            )
        )
    except Exception:
        return False


def _canonical_actor_key(entity_id, raw_name="", instance_id="", entity_type="", creature_type=""):
    """Build stable per-instance entity key (`recordId#instance_id`) for generic OpenMW actors."""
    base_id = str(entity_id or "").strip()
    inst = str(instance_id or "").strip()
    if not base_id:
        return ""
    # MWSE native reference ID is already unique; never append the same ID again.
    if "#" in base_id or not inst or inst.casefold() == base_id.casefold():
        return base_id
    if not _is_generic_actor_identity(base_id, raw_name, entity_type=entity_type, creature_type=creature_type):
        return base_id
    try:
        from sentient_core import name_generator as _ng
        return str(_ng.canonical_generic_entity_key(base_id, inst, is_generic=True))
    except Exception:
        return f"{base_id}#{inst}"


def _resolve_actor_identity(
    world_id,
    entity_id,
    raw_name,
    *,
    race="",
    gender="",
    role="",
    entity_type="NPC",
    instance_id="",
    creature_type="",
):
    """Resolve canonical (effective_id, display_name) for any NPC/creature (vanilla or modded)."""
    base_id = str(entity_id or "").strip()
    raw_disp = str(raw_name or base_id).strip()
    if not base_id or base_id.lower() in ("player", "narrator"):
        return base_id, raw_disp

    inst = str(instance_id or "").strip()
    ctype = str(creature_type or "").strip()
    effective_id = _canonical_actor_key(base_id, raw_disp, inst, entity_type=entity_type, creature_type=ctype)
    if not gameplay.is_on("GENERATED_NAMES_ENABLED"):
        # Generated names switched off: keep each actor's own memory slot, but show the game's
        # own name (e.g. "Guard"), so naming mods and vanilla names are left alone.
        from sentient_core import name_generator as _ng
        return effective_id, (_ng.strip_instance_number(raw_disp) or raw_disp)
    inferred_race = _infer_actor_race(base_id, raw_disp, race, entity_type, creature_type=ctype)
    effective_role = str(role or "").strip() or (
        "creature" if "creature" in str(entity_type or "").lower() else "citizen"
    )
    clean_gender = str(gender or "").strip()

    try:
        display_name = mw_memory.get_clean_name_for_display(
            world_id,
            effective_id,
            raw_disp,
            race=inferred_race,
            role=effective_role,
            gender=clean_gender,
            instance_id=inst,
            entity_type=str(entity_type or ""),
            creature_type=ctype,
        )
    except TypeError:
        display_name = mw_memory.get_clean_name_for_display(
            world_id,
            effective_id,
            raw_disp,
            race=inferred_race,
            role=effective_role,
        )
    return effective_id, str(display_name or raw_disp).strip()


def _nearby_actor_type(entity):
    """Distinguish reference kinds from actors before doing naming or dialogue work."""
    stats = entity.get("stats") if isinstance(entity.get("stats"), dict) else {}
    value = str(entity.get("type") or entity.get("entity_type") or stats.get("entity_type") or "").strip()
    kind = re.sub(r"[^a-z0-9]", "", value.casefold())
    if kind in {"npc", "creature"}:
        return value
    if not kind and (entity.get("npc_id") or entity.get("race") or stats.get("race")
                     or entity.get("creature_type") or stats.get("creature_type")):
        return "Creature" if entity.get("creature_type") or stats.get("creature_type") else "NPC"
    return ""


def _resolve_actor_dict(world_id, actor_obj):
    """Return a shallow copy of an actor dict with persistent custom name & per-instance key."""
    if not isinstance(actor_obj, dict):
        return actor_obj
    out = dict(actor_obj)
    raw_id = str(out.get("id") or out.get("npc_id") or out.get("record_id") or "").strip()
    if not raw_id or raw_id.lower() in ("player", "narrator"):
        return out
    etype = str(out.get("type") or out.get("entity_type") or "NPC").strip()
    if etype.lower() in ("door", "container", "activator", "static", "item", "weapon", "armor", "book"):
        return out
    stats = out.get("stats") if isinstance(out.get("stats"), dict) else {}
    raw_name = str(out.get("raw_name") or out.get("name") or raw_id).strip()
    inst = str(out.get("instance_id") or "").strip()
    race = out.get("race") or stats.get("race") or ""
    gender = out.get("gender") or stats.get("gender") or ""
    role = out.get("class") or stats.get("class") or etype
    ctype = str(out.get("creature_type") or stats.get("creature_type") or "").strip()
    eff_id, disp_name = _resolve_actor_identity(
        world_id,
        raw_id,
        raw_name,
        race=race,
        gender=gender,
        role=role,
        entity_type=etype,
        instance_id=inst,
        creature_type=ctype,
    )
    out.setdefault("raw_id", raw_id.split("#", 1)[0])
    out.setdefault("raw_name", raw_name)
    out["id"] = eff_id
    if "npc_id" in out:
        out["npc_id"] = eff_id
    out["name"] = disp_name
    inferred_race = _infer_actor_race(raw_id, raw_name, race, etype)
    if not out.get("race") or str(out.get("race")).strip().lower() in ("unknown", "none"):
        out["race"] = inferred_race
    return out


def record_player_sighting(world_id, actor_key, cell, *, player_name="", player_race="", npc_name=""):
    """Record that an actor currently has live LOS + detection of the player in `cell`."""
    w_str = str(world_id or "").strip()
    akey = str(actor_key or "").strip().lower()
    if not w_str or not akey or akey in ("player", "narrator"):
        return
    now = time.monotonic()
    entry = {
        "ts": now,
        "cell": str(cell or "").strip().lower(),
        "player_name": str(player_name or "").strip(),
        "player_race": str(player_race or "").strip(),
        "npc_name": str(npc_name or actor_key).strip(),
    }
    with _recent_sightings_lock:
        _recent_player_sightings[(w_str, akey)] = entry
        if len(_recent_player_sightings) > 512:
            expired = [
                k for k, v in _recent_player_sightings.items()
                if (now - float(v.get("ts") or 0.0)) > _RECENT_SIGHTING_WINDOW_SECONDS
            ]
            for k in expired:
                _recent_player_sightings.pop(k, None)


def _extract_actor_los_and_det(actor_obj):
    if not isinstance(actor_obj, dict):
        return False, False
    los_val = actor_obj.get("los_to_player")
    if los_val is None:
        los_obj = actor_obj.get("line_of_sight")
        if isinstance(los_obj, dict) and los_obj.get("available") is not False:
            los_val = los_obj.get("visible")
    det_val = actor_obj.get("detected_player")
    if det_val is None:
        det_obj = actor_obj.get("detection")
        if isinstance(det_obj, dict) and det_obj.get("available") is not False:
            det_val = det_obj.get("detected")
    return (los_val is True), (det_val is True)


def record_sightings_from_payload(world_id, request_data):
    """Scan any incoming engine payload and record live LOS+detection sightings."""
    if not world_id or not isinstance(request_data, dict):
        return
    p_data = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
    active_cell = str(request_data.get("active_cell") or p_data.get("cell") or "").strip()
    player_name = str(p_data.get("name") or "").strip()
    player_race = str(p_data.get("race") or "").strip()

    # Honor explicit negative top-level perception overrides for the primary target NPC
    top_npc_raw = str(request_data.get("npc_id") or "").strip()
    top_target = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else {}
    top_inst = str(request_data.get("instance_id") or top_target.get("instance_id") or "").strip()
    top_name = str(request_data.get("npc") or top_target.get("name") or top_npc_raw).strip()
    top_key = _canonical_actor_key(top_npc_raw, top_name, top_inst).lower() if top_npc_raw else ""
    suppressed_keys = set()
    if top_key and (request_data.get("los_to_player") is False or request_data.get("detected_player") is False):
        suppressed_keys.add(top_key)
        suppressed_keys.add(top_npc_raw.lower())

    def _maybe_record(actor_obj):
        if not isinstance(actor_obj, dict):
            return
        raw_id = str(actor_obj.get("id") or actor_obj.get("npc_id") or "").strip()
        if not raw_id or raw_id.lower() in ("player", "narrator"):
            return
        raw_name = str(actor_obj.get("raw_name") or actor_obj.get("name") or raw_id).strip()
        inst = str(actor_obj.get("instance_id") or "").strip()
        eff_key = _canonical_actor_key(raw_id, raw_name, inst).lower()
        if eff_key in suppressed_keys or raw_id.lower() in suppressed_keys:
            return
        has_los, has_det = _extract_actor_los_and_det(actor_obj)
        if has_los and has_det:
            record_player_sighting(
                world_id,
                eff_key,
                active_cell or str(actor_obj.get("cell") or ""),
                player_name=player_name,
                player_race=player_race,
                npc_name=str(actor_obj.get("name") or raw_name),
            )

    for ent in (request_data.get("nearby_entities") or []):
        _maybe_record(ent)
    for part in (request_data.get("participants") or []):
        _maybe_record(part)
    for grp in (request_data.get("candidate_groups") or []):
        if isinstance(grp, list):
            for part in grp:
                _maybe_record(part)
    if top_target:
        _maybe_record(top_target)
    if top_key and request_data.get("los_to_player") is True and request_data.get("detected_player") is True:
        record_player_sighting(
            world_id,
            top_key,
            active_cell,
            player_name=player_name,
            player_race=player_race,
            npc_name=top_name,
        )


def get_recently_detected_speakers(world_id, participants, active_cell=""):
    """Return `(witness_names, meta)` for participants who spotted the player in this cell within 180s."""
    w_str = str(world_id or "").strip()
    if not w_str or not participants:
        return [], {}
    now = time.monotonic()
    cell_low = str(active_cell or "").strip().lower()
    witnesses = []
    seen_names = set()
    meta = {}

    with _recent_sightings_lock:
        for p_obj in participants:
            if not isinstance(p_obj, dict):
                continue
            pid = str(p_obj.get("id") or p_obj.get("npc_id") or "").strip()
            pname = str(p_obj.get("name") or pid).strip()
            raw_name = str(p_obj.get("raw_name") or pname).strip()
            inst = str(p_obj.get("instance_id") or "").strip()
            if not pid:
                continue
            eff_key = _canonical_actor_key(pid, raw_name, inst).lower()
            entry = _recent_player_sightings.get((w_str, eff_key))
            if entry is None and "#" not in eff_key and pid.lower() != eff_key:
                entry = _recent_player_sightings.get((w_str, pid.lower()))
            if not entry:
                continue
            age = now - float(entry.get("ts") or 0.0)
            if age > _RECENT_SIGHTING_WINDOW_SECONDS:
                _recent_player_sightings.pop((w_str, eff_key), None)
                continue
            seen_cell = str(entry.get("cell") or "").strip().lower()
            if cell_low and seen_cell and seen_cell != cell_low:
                continue
            label = pname or str(entry.get("npc_name") or pid)
            if label.lower() not in seen_names:
                seen_names.add(label.lower())
                witnesses.append(label)
            if not meta.get("player_race") and entry.get("player_race"):
                meta["player_race"] = entry["player_race"]
            meta["age_seconds"] = min(float(meta.get("age_seconds", age)), age)
    return witnesses, meta

KNOWN_INITIALIZED_NPCS = set() # Set of (world_id, npc_id.lower())
PENDING_PREGEN_QUEUE = []      # List of candidate dicts
PREGEN_IN_FLIGHT = set()       # (world_id, npc_id.lower()) of bios being written right now
PREGEN_LOCK = threading.Lock()
PREGEN_EVENT = threading.Event()

def _pregen_key(candidate):
    return (candidate.get("world_id"), str(candidate.get("id", "")).lower())

def _take_pregen_batch(limit):
    """Up to `limit` waiting candidates, now counted as in flight."""
    with PREGEN_LOCK:
        batch = PENDING_PREGEN_QUEUE[:limit]
        del PENDING_PREGEN_QUEUE[:len(batch)]
        PREGEN_IN_FLIGHT.update(_pregen_key(c) for c in batch)
    return batch

def _release_pregen_batch(batch, requeue=False):
    """These candidates are no longer in flight; with requeue they wait again, first in line."""
    with PREGEN_LOCK:
        if requeue:
            PENDING_PREGEN_QUEUE[:0] = batch
        PREGEN_IN_FLIGHT.difference_update(_pregen_key(c) for c in batch)

def build_batch_personality_init_prompt(candidates, *, object_envelope=False):
    char_descs = []
    for i, c in enumerate(candidates, 1):
        desc = (
            f"{i}. ID: {c['id']} | Name: {c['name']} | Type: {c['type']} | "
            f"Race: {c['race']} | Class: {c['class']} | Gender: {c['gender']} | "
            f"Faction: {c['faction']} | Location: {c['cell']}"
        )
        char_descs.append(desc)
    
    chars_text = "\n".join(char_descs)
    response_shape = 'raw JSON object with a "bios" array' if object_envelope else "raw JSON array"
    opening, closing = ('{"bios": [', ']}') if object_envelope else ("[", "]")
    prompt = (
        "You are the Morrowind Master Mind personality engine for The Elder Scrolls III: Morrowind.\n"
        "Generate a distinct, immersive, lore-accurate personality and 1-2 realistic long-term goals "
        "grounded in Third Era Vvardenfell for each of the following characters.\n\n"
        "Characters to initialize:\n"
        f"{chars_text}\n\n"
        "Directives:\n"
        "- Personality Summary: 1-2 sentences capturing their demeanor, accent/tone, and attitude toward life on Vvardenfell.\n"
        "- Long-term Goals: 1-2 practical motivations anchored to their current job, faction, or survival (no random desires to leave).\n"
        "- Maintain authentic Third Era lore (Dunmer pride/suspicion, Imperial commerce, Ashlander tradition, Guild duties).\n\n"
        f"Output MUST be a single {response_shape} containing one entry per character, matching this shape:\n"
        f"{opening}\n"
        "  {\n"
        '    "id": "<Exact character ID>",\n'
        '    "personality_summary": "<Summary text>",\n'
        '    "long_term_goals": "<Goals text>"\n'
        "  }\n"
        f"{closing}"
    )
    return prompt

def discover_and_queue_nearby_entities(world_id, nearby_entities, active_cell):
    """
    Scans incoming nearby entities, identifies uninitialized actors,
    seeds instant baselines, and queues them for batched pre-generation.
    """
    global PENDING_PREGEN_QUEUE
    if not world_id or not nearby_entities or not isinstance(nearby_entities, list):
        return

    new_candidates = []
    scripted_count = 0
    scripted = LLM_CONFIG.get("game_data_bios")
    db = open_db(world_id)
    cursor = db.cursor() if db else None

    with PREGEN_LOCK:
        queued_ids = {c["id"].lower() for c in PENDING_PREGEN_QUEUE if c.get("world_id") == world_id}
        queued_ids |= {npc_id for (w_id, npc_id) in PREGEN_IN_FLIGHT if w_id == world_id}

        for ent in nearby_entities:
            if not isinstance(ent, dict):
                continue
            raw_ent_id = str(ent.get("id") or ent.get("record_id") or "").strip()
            if not raw_ent_id or raw_ent_id.lower() == "player":
                continue

            ent_type = _nearby_actor_type(ent)
            stats = ent.get("stats") if isinstance(ent.get("stats"), dict) else {}
            if not ent_type:
                continue

            raw_actor_name = str(ent.get("raw_name") or ent.get("name") or raw_ent_id).strip()
            ent_instance_id = str(ent.get("instance_id") or "").strip()
            ent_creature_type = str(ent.get("creature_type") or stats.get("creature_type") or "").strip()
            c_race = _infer_actor_race(
                raw_ent_id,
                raw_actor_name,
                ent.get("race") or stats.get("race") or "",
                ent_type,
                creature_type=ent_creature_type,
            )
            c_gender = ent.get("gender") or stats.get("gender") or "Unknown"
            c_class = ent.get("class") or stats.get("class") or ("" if scripted else ("creature" if "creature" in ent_type.lower() else "citizen"))
            c_faction = ent.get("faction") or stats.get("faction") or "None"
            ent_id, resolved_actor_name = _resolve_actor_identity(
                world_id,
                raw_ent_id,
                raw_actor_name,
                race=str(c_race),
                gender=str(c_gender),
                role=str(c_class),
                entity_type=ent_type or "NPC",
                instance_id=ent_instance_id,
                creature_type=ent_creature_type,
            )
            if not ent_id or ent_id.lower() in queued_ids:
                continue
            cache_key = (world_id, ent_id.lower())
            base_ent_id = ent_id.split("#", 1)[0]
            bio_fingerprint = hashlib.sha256(json.dumps({
                "name": raw_actor_name,
                "race": str(c_race),
                "gender": str(c_gender),
                "class": str(c_class),
                "faction": str(c_faction),
            }, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:32]
            bio_revision = 0

            # Check SQLite and invalidate only when authoritative actor facts
            # change.  This keeps bios stable while still allowing faction,
            # class, race, or identity changes to trigger a new batch job.
            is_in_db = False
            if cursor:
                try:
                    cursor.execute("""SELECT initialized, COALESCE(bio_fingerprint, ''),
                                           COALESCE(bio_revision, 0)
                                      FROM character_personality
                                     WHERE world_id = ? AND LOWER(npc_id) = ?""",
                                   (world_id, ent_id.lower()))
                    row = cursor.fetchone()
                    if row:
                        bio_revision = int(row[2] or 0)
                    if row and row[0] and row[1] == bio_fingerprint:
                        is_in_db = True
                        KNOWN_INITIALIZED_NPCS.add(cache_key)
                    elif row and row[1] != bio_fingerprint:
                        bio_revision += 1
                        cursor.execute("""UPDATE character_personality
                                            SET initialized = 0, bio_fingerprint = ?, bio_revision = ?
                                          WHERE world_id = ? AND npc_id = ?""",
                                       (bio_fingerprint, bio_revision, world_id, ent_id))
                        db.commit()
                except Exception:
                    pass

            if not is_in_db:
                # 0-Token Canon Check: Named NPCs in Morrowind.esm/Tribunal.esm/Bloodmoon.esm
                # already have deterministic canon lore in data/esm_npc_canon.json. Seed them
                # as initialized=1 immediately without spending background LLM tokens.
                canon_entry = prompt_generator.get_canonical_npc_lore(base_ent_id, raw_actor_name)
                if scripted:
                    if cursor:
                        try:
                            summary, goals = _game_data_bio(
                                raw_ent_id.split("#", 1)[0], resolved_actor_name,
                                race=c_race, role=c_class, faction=c_faction,
                                entity_type="Creature" if "creature" in ent_type.lower() else "NPC",
                                canon=canon_entry,
                            )
                            cursor.execute("""INSERT OR REPLACE INTO character_personality
                                              (world_id, npc_id, personality_summary, long_term_goals,
                                               initialized, bio_revision, bio_fingerprint)
                                              VALUES (?, ?, ?, ?, 1, ?, ?)""",
                                           (world_id, ent_id, summary, goals, bio_revision, bio_fingerprint))
                            db.commit()
                            KNOWN_INITIALIZED_NPCS.add(cache_key)
                            queued_ids.add(ent_id.lower())
                            scripted_count += 1
                        except Exception as ex:
                            print(f"[AI CORE DISCOVERY] Could not save game-data bio: {ex}")
                    continue  # A write failure also must not become a paid batch.
                if canon_entry and cursor:
                    try:
                        canon_sum = canon_entry.get("home_details") or f"Established resident of {canon_entry.get('cell', active_cell)}."
                        canon_goals = f"Maintain home at {canon_entry.get('residence', active_cell)} and conduct daily affairs in {canon_entry.get('cell', active_cell)}."
                        cursor.execute("""INSERT OR REPLACE INTO character_personality
                                         (world_id, npc_id, personality_summary, long_term_goals,
                                          initialized, bio_revision, bio_fingerprint)
                                         VALUES (?, ?, ?, ?, 1, ?, ?)""",
                                       (world_id, ent_id, canon_sum, canon_goals, bio_revision, bio_fingerprint))
                        db.commit()
                        KNOWN_INITIALIZED_NPCS.add(cache_key)
                        continue
                    except Exception:
                        pass

                # Generic actors already received their persistent custom lore name above.
                c_name = resolved_actor_name
                # Instant baseline seed in SQLite so no delay if player talks immediately
                if cursor:
                    try:
                        base_sum = f"A {c_race} {c_class} residing on the island of Vvardenfell."
                        base_goals = f"Carry out daily responsibilities as a {c_class} and survive."
                        cursor.execute("""INSERT OR IGNORE INTO character_personality
                                         (world_id, npc_id, personality_summary, long_term_goals,
                                          initialized, bio_revision, bio_fingerprint)
                                         VALUES (?, ?, ?, ?, 0, ?, ?)""",
                                       (world_id, ent_id, base_sum, base_goals, bio_revision, bio_fingerprint))
                        db.commit()
                    except Exception:
                        pass

                cand_info = {
                    "world_id": world_id,
                    "id": ent_id,
                    "name": c_name,
                    "type": "Creature" if "creature" in ent_type.lower() else "NPC",
                    "race": c_race,
                    "gender": c_gender,
                    "class": c_class,
                    "faction": c_faction,
                    "cell": active_cell or "Vvardenfell",
                    "bio_revision": bio_revision,
                    "bio_fingerprint": bio_fingerprint,
                }
                new_candidates.append(cand_info)
                PENDING_PREGEN_QUEUE.append(cand_info)
                queued_ids.add(ent_id.lower())

    if db:
        try:
            db.close()
        except Exception:
            pass

    if scripted_count:
        console.feed(f"Bios built from game data for {scripted_count} nearby people (0 AI calls).", "quiet", log=False)
    if new_candidates:
        print(f"[AI CORE DISCOVERY] Discovered {len(new_candidates)} uninitialized NPC(s) in {active_cell}: {', '.join(c['name'] for c in new_candidates)}. Queued for batch pre-generation.")
        PREGEN_EVENT.set()

def _recover_partial_bio_objects(raw_json):
    """Extract any complete bio objects from a truncated or fenced JSON array."""
    if not raw_json:
        return []
    cleaned = re.sub(r"<(?:thought|think)>.*?</(?:thought|think)>", "", str(raw_json), flags=re.DOTALL | re.IGNORECASE).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    decoder = json.JSONDecoder()
    recovered = []
    idx = 0
    length = len(cleaned)
    while idx < length:
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict) and obj.get("personality_summary"):
                recovered.append(obj)
            idx = end
        except Exception:
            idx = brace + 1
    return recovered

def _save_pregenerated_bios(w_id, cand_list, raw_json):
    """Store the bios from one batch reply; returns how many were saved."""
    if not raw_json:
        return 0
    parsed_array = extract_json_from_text(raw_json)
    if isinstance(parsed_array, dict):
        if "personality_summary" in parsed_array:
            parsed_array = [parsed_array]
        else:
            for val in parsed_array.values():
                if isinstance(val, list):
                    parsed_array = val
                    break
            if isinstance(parsed_array, dict):
                dict_items = [v for v in parsed_array.values() if isinstance(v, dict) and "personality_summary" in v]
                if dict_items:
                    parsed_array = dict_items
    if not isinstance(parsed_array, list):
        recovered = _recover_partial_bio_objects(raw_json)
        if recovered:
            parsed_array = recovered
    if not isinstance(parsed_array, list):
        return 0
    db = open_db(w_id)
    if not db:
        return 0
    saved = 0
    cur = db.cursor()
    for item in parsed_array:
        if isinstance(item, dict):
            c_id = item.get("id") or item.get("npc_id") or item.get("name")
            c_sum = item.get("personality_summary")
            c_goals = item.get("long_term_goals")
            if c_sum:
                try:
                    c_id_low = str(c_id or "").strip().lower()
                    candidate_meta = next(
                        (
                            candidate for candidate in cand_list
                            if str(candidate.get("id", "")).strip().lower() == c_id_low
                            or str(candidate.get("name", "")).strip().lower() == c_id_low
                        ),
                        None,
                    )
                    if candidate_meta is None and len(cand_list) == 1 and len(parsed_array) == 1:
                        candidate_meta = cand_list[0]
                    if candidate_meta is None:
                        candidate_meta = {}
                    authoritative_id = str(candidate_meta.get("id") or c_id or "").strip()
                    if not authoritative_id:
                        continue
                    bio_revision = int(candidate_meta.get("bio_revision", 0) or 0)
                    bio_fingerprint = str(candidate_meta.get("bio_fingerprint", ""))
                    cur.execute("""UPDATE character_personality
                                    SET personality_summary = ?, long_term_goals = ?,
                                        initialized = 1, bio_revision = ?,
                                        bio_fingerprint = ?, bio_updated_at = CURRENT_TIMESTAMP
                                  WHERE world_id = ? AND LOWER(npc_id) = LOWER(?)""",
                                (str(c_sum), str(c_goals or ""), bio_revision,
                                 bio_fingerprint, w_id, authoritative_id))
                    if cur.rowcount == 0:
                        cur.execute("""INSERT INTO character_personality
                                       (world_id, npc_id, personality_summary, long_term_goals,
                                        initialized, bio_revision, bio_fingerprint, bio_updated_at)
                                       VALUES (?, ?, ?, ?, 1, ?, ?, CURRENT_TIMESTAMP)""",
                                    (w_id, authoritative_id, str(c_sum), str(c_goals or ""),
                                     bio_revision, bio_fingerprint))
                    KNOWN_INITIALIZED_NPCS.add((w_id, authoritative_id.lower()))
                    saved += 1
                except Exception as db_e:
                    print(f"[AI CORE ERROR] Failed to save pre-generated personality: {db_e}")
    db.commit()
    db.close()
    return saved

def batch_pregen_worker(api_key, default_model, lightweight_model):
    """
    Dedicated background worker that batch pre-generates NPC personalities in a single LLM call.
    It waits while the player or radiant speech is active, and a call already running when one
    starts is dropped and its batch put back in the queue, so dialogue never waits behind it.
    """
    print(f"[AI CORE PREGEN] Background Batch Pre-Generation Worker Active (Model: {lightweight_model or default_model}).")
    def _pregen_should_stop():
        return background_should_wait() or _radiant_lock.locked()

    # Only background biographies are throttled. Direct dialogue and ambient scenes
    # don't share this clock. Let a single newly discovered NPC wait for its neighbors.
    cloud_pregen = LLM_CONFIG.get("provider") in ("openrouter", "gemini")
    next_cloud_bio_at = time.monotonic() + 10.0
    while not should_shutdown:
        try:
            PREGEN_EVENT.wait(timeout=2.0)
            PREGEN_EVENT.clear()

            # Debounce briefly to collect all nearby NPCs in cell
            time.sleep(1.0)
            if _pregen_should_stop() or (cloud_pregen and time.monotonic() < next_cloud_bio_at):
                continue

            # Up to 4 candidates per call so local models finish cleanly without mid-JSON truncation
            by_world = {}
            for c in _take_pregen_batch(4):
                by_world.setdefault(c["world_id"], []).append(c)

            for w_id, cand_list in by_world.items():
                if _pregen_should_stop() or (cloud_pregen and time.monotonic() < next_cloud_bio_at):
                    _release_pregen_batch(cand_list, requeue=True)
                    continue
                if cloud_pregen:
                    next_cloud_bio_at = time.monotonic() + 30.0
                started = time.perf_counter()
                stopped = False
                saved = 0
                try:
                    use_object = LLM_CONFIG.get("provider") == "openrouter"
                    raw_json = call_gemini_single_prompt(
                        api_key=api_key,
                        model=lightweight_model or default_model,
                        prompt=build_batch_personality_init_prompt(cand_list, object_envelope=use_object),
                        max_tokens=max(600, min(1400, len(cand_list) * 260)),
                        system_instruction=(
                            'You are the Morrowind Master Mind personality engine. Output one JSON object with a "bios" array.'
                            if use_object else "You are the Morrowind Master Mind personality engine. Output strictly a JSON array."
                        ),
                        response_mime_type="application/json",
                        should_stop=_pregen_should_stop,
                        single_attempt=cloud_pregen,
                    )
                    saved = _save_pregenerated_bios(w_id, cand_list, raw_json)
                except StreamStopped:
                    stopped = True
                finally:
                    _release_pregen_batch(cand_list, requeue=stopped)
                seconds = time.perf_counter() - started
                if stopped:
                    print(f"[AI CORE PREGEN] Bios for {len(cand_list)} NPC(s): stopped after {seconds:.1f}s for a conversation; back in the queue.")
                    if background_should_wait():
                        console.feed(f"Paused bios for {len(cand_list)} nearby people so your conversation goes first.", "quiet", log=False)
                else:
                    print(f"[AI CORE PREGEN] Bios for {len(cand_list)} NPC(s): {saved} saved in {seconds:.1f}s.")
                    if saved:
                        console.feed(f"Bios ready for {saved} of {len(cand_list)} nearby people ({seconds:.0f} s).", "quiet", log=False)
                    else:
                        console.feed(f"Bios for {len(cand_list)} nearby people failed; they will be tried again.", "warn", log=False)
                        time.sleep(10.0)
        except Exception as e:
            print(f"[AI CORE PREGEN ERROR] Exception in pregen worker: {e}")
            time.sleep(2.0)

def _quest_field_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    text = str(value).strip()
    return [text] if text else []


def persist_organic_quest_seed(world_id, quest):
    """Store a narrative quest seed without granting items or changing game state."""
    if not isinstance(quest, dict):
        return None
    title = str(quest.get("title") or "").strip()
    if not title:
        return None
    description = str(quest.get("description") or quest.get("motivation") or "").strip()
    giver = str(
        quest.get("giver_npc_id")
        or quest.get("originating_npc_id")
        or quest.get("origin_npc_id")
        or "Narrator"
    ).strip()
    quest_id = str(quest.get("quest_id") or "").strip()
    if not quest_id:
        seed = json.dumps({"world_id": world_id, "title": title, "giver": giver}, sort_keys=True)
        quest_id = "organic_" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:20]
    quest_id = re.sub(r"[^A-Za-z0-9_.-]", "_", quest_id)[:96]
    db = open_db(world_id)
    if not db:
        return None
    try:
        cur = db.cursor()
        cur.execute("SELECT quest_id FROM custom_quests WHERE quest_id = ?", (quest_id,))
        if cur.fetchone():
            return quest_id
        values = (
            quest_id,
            world_id,
            title,
            description,
            giver,
            str(quest.get("status") or "offered"),
            str(quest.get("faction_id") or "").strip(),
            str(quest.get("motivation") or "").strip(),
            json.dumps(_quest_field_list(quest.get("known_facts")), ensure_ascii=False),
            json.dumps(_quest_field_list(quest.get("unknown_facts")), ensure_ascii=False),
            str(quest.get("stakes") or "").strip(),
            str(quest.get("location") or "").strip(),
            json.dumps(_quest_field_list(quest.get("possible_outcomes")), ensure_ascii=False),
            str(quest.get("player_involvement") or "").strip(),
            json.dumps(_quest_field_list(quest.get("memory_consequences")), ensure_ascii=False),
            json.dumps({"source": "organic_campaign_compression"}, ensure_ascii=False),
        )
        cur.execute(
            """INSERT INTO custom_quests
               (quest_id, world_id, title, description, giver_npc_id, status,
                faction_id, motivation, known_facts, unknown_facts, stakes,
                location, possible_outcomes, player_involvement,
                memory_consequences, provenance)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            values,
        )
        db.commit()
        return quest_id
    finally:
        db.close()



def _grounded_observation_reply(prompt, request, earlier):
    """Answer a direct question about present state or the actual transcript before asking a model to guess."""
    q = " ".join(str(prompt or "").strip().split())
    low = q.casefold()
    memory_question = re.search(r"\b(?:what did i (?:ask|say|tell)\b|do you remember (?:what|anything) i (?:said|asked|told)\b|"
                                r"do you remember our (?:earlier|previous) conversation\b)", low)
    if memory_question:
        ignored = {"what","about","before","earlier","remember","anything","said","asked","ask","told","tell",
                   "you","have","conversation","previous","this","that","your","our","from","did"}
        tokens = {w for w in re.findall(r"[a-z]{4,}", low) if w not in ignored}
        prior = []
        for item in reversed(list(earlier or ())[-30:]):
            if not isinstance(item,dict) or item.get("role")!="user":
                continue
            text = str(item.get("text") or "").strip()
            if text.startswith("[Context for this turn]"):
                text = text.rsplit("\n\n",1)[-1].strip()
            if not text or text.startswith(("[","System:","Greet the player","Describe")) or text==q:
                continue
            if len(text)>250:
                continue
            prior.append(text)
        if not prior:
            return "We've only just spoken. I don't recall an earlier conversation about that."
        selected = next((v for v in prior if not tokens or tokens.intersection(re.findall(r"[a-z]{4,}",v.casefold()))),None)
        if selected is None:
            return "I remember speaking with you, but I don't recall that particular detail."
        quote = selected.replace('"', "'").strip()
        return 'You said, "' + quote + ('"' if quote[-1] in ".!?" else '."')
    physical = re.search(r"\b(?:gate|door)\b",low)
    state = re.search(r"\b(?:locked|unlocked|open|closed|shut|latched)\b",low)
    if physical and state and ("?" in q or re.search(r"\b(?:is|whether|was|do you know)\b",low)):
        # The player's nearby list is not automatically the NPC's observation.
        # Only explicit NPC visibility plus a live boolean can authorize a claim.
        noun=physical.group(0)
        candidates=[]
        for obj in request.get("nearby_entities") or []:
            if not isinstance(obj,dict):continue
            kind=str(obj.get("type") or obj.get("entity_type") or "").casefold()
            name=str(obj.get("name") or "").casefold()
            if kind!="door" or noun not in name:continue
            if not (obj.get("seen_by_target") is True or obj.get("los_to_npc") is True):continue
            candidates.append(obj)
        if len(candidates)==1:
            obj=candidates[0]
            if state.group(0) in ("locked","unlocked","latched") and type(obj.get("locked")) is bool:
                return f"As far as I can see, the {noun} is " + ("locked." if obj["locked"] else "unlocked.")
            if state.group(0) in ("open","closed","shut") and type(obj.get("open")) is bool:
                return f"As far as I can see, the {noun} is " + ("open." if obj["open"] else "closed.")
        return f"I can't tell you whether the {noun} is {state.group(0)} from here."
    return None


def _grounded_service_reply(world_id, npc_id, raw_id, npc_name, prompt, request, target):
    """An observed room visit, tracked in the existing organic quest and save database."""
    text = " ".join(str(prompt or "").casefold().replace("\u2019", "'").split())
    if not text or text.startswith(("greet the player", "speak a short", "the player ", "describe what")):
        return None
    ask = bool(re.search(r"\b(?:i (?:want|wish|would like|hope) to serve|may i serve|can i serve|"
                         r"let me serve|offer my service|enter your service|swear fealty|"
                         r"want to work for you|can i work for you|do you have (?:any )?work)\b", text))
    accept = bool(re.fullmatch(r"(?:i accept(?: the task)?|i(?:'ll| will) do it|i take the task|i agree to the task)[.! ]*", text))
    decline = bool(re.fullmatch(r"(?:i decline(?: the task)?|i refuse the task|i won't do it)[.! ]*", text))
    report = bool(re.search(r"\b(?:i (?:went|visited|reached|made it)|i(?:'ve| have) been|"
                            r"reporting back|the (?:job|task) is done|i (?:finished|completed) the (?:job|task))\b", text))
    if not any((ask, accept, decline, report)):
        return None
    if target.get("in_combat") or target.get("hostile") or request.get("in_combat"):
        return "This is no time to offer me service."
    place = str(request.get("active_cell") or (request.get("player_data") or {}).get("cell") or "").strip()
    record_id = str(raw_id or "").split("#", 1)[0]
    if not record_id:
        return None
    # The ID is stable across save forks; each save already has its own quest rows.
    qid = "grounded_service_" + hashlib.sha1(str(npc_id).casefold().encode()).hexdigest()[:18]
    db = open_db(world_id)
    if not db:
        return "I cannot take on a pledge just now." if ask else None
    try:
        with db:
            row = db.execute("SELECT title,status,location FROM custom_quests WHERE quest_id=? AND world_id=?",
                             (qid, world_id)).fetchone()
            if row:
                title, status, room = row
                name = room.split(",", 1)[-1].strip()
                if status == "offered":
                    if accept or decline:
                        new = "active" if accept else "declined"
                        db.execute("UPDATE custom_quests SET status=? WHERE quest_id=? AND status='offered'", (new,qid))
                        return ("Very well. Go to the " + name + " and report back to me.") if accept else "Then we have no agreement."
                    return ("I haven't heard your answer. Will you go to the " + name + " for me?") if ask or report else None
                if status == "active":
                    return "Go to the " + name + " first. Then come back to me."
                if status == "objective_met":
                    if report:
                        db.execute("UPDATE custom_quests SET status='completed' WHERE quest_id=? AND status='objective_met'", (qid,))
                        return "You've kept your word. You have my thanks. That was a personal service, not a rank."
                    return "You've reached the " + name + ". Report back when you're ready to speak about it."
                if status == "completed":
                    return "You kept your word when I last asked. I have no new work for you just now." if ask or report else None
                if not ask:
                    return None
            if not ask:
                return None
            profile = _world.engine().adapter.record_profile(record_id)
            if not profile:
                return "I can't offer you a post."
            home, role, _record_factions = profile
            authority = re.search(r"\b(?:lord|lady|steward|master|captain|magistrate|guildmaster|chief|abbot)\b",
                                  str(npc_name) + " " + str(role), re.I)
            if not authority or not home or not place:
                return "I have no authority to take you into service here."
            raw_disposition = target.get("disposition")
            if raw_disposition is None and isinstance(target.get("stats"), dict):
                raw_disposition = target["stats"].get("disposition")
            try:
                disposition = float(raw_disposition) if raw_disposition is not None else None
            except (ValueError, TypeError):
                disposition = None
            if disposition is not None and disposition < 35:
                return "No. I don't know you well enough to trust you with my business."
            if home.casefold() != place.casefold():
                return "Speak to me at my usual post before we discuss service."
            rooms = _world.engine().adapter.local_rooms(place, home)
            if not rooms:
                return "I have no suitable duty to offer you here."
            # Only named, reachable rooms. Choose by role; ties are stable for this actor and save.
            interests = ("cellar", "store", "kitchen") if re.search(r"\b(?:lord|lady|steward|master)\b",
                                                                   str(npc_name).casefold()) else ("hall", "gate", "court")
            room = min(rooms, key=lambda name: (
                not any(term in name.split(",",1)[-1].casefold() for term in interests),
                hashlib.sha256((qid + name).encode()).hexdigest()))
            short = room.split(",",1)[-1].strip()
            objective = f"Visit {room}, then report back to {npc_name}."
            if row:
                db.execute("""UPDATE custom_quests SET title=?,description=?,location=?,status='offered',objectives=?
                              WHERE quest_id=? AND status='declined'""",
                           (f"A duty for {npc_name}", objective, room, json.dumps([objective]), qid))
            else:
                db.execute("""INSERT OR IGNORE INTO custom_quests
                    (quest_id,world_id,title,description,giver_npc_id,status,faction_id,location,objectives,provenance)
                    VALUES (?,?,?,?,?,'offered','',?,?,?)""",
                    (qid,world_id,f"A duty for {npc_name}",objective,str(npc_id),room,json.dumps([objective]),
                     json.dumps({"source":"grounded_service","objective":"room_visit_then_report"})))
            return "If you want to serve, start with a small duty. Visit the " + short + " and report back. Do you accept?"
    finally:
        db.close()


def _grounded_room_arrival(world_id, request):
    entry = request.get("room_arrival")
    if not isinstance(entry, dict):
        return False
    origin, room = (str(entry.get(k) or "").strip() for k in ("from_cell", "to_cell"))
    if not entry.get("interior") or not room or room.casefold() == origin.casefold():
        return True
    player = str((request.get("player_data") or {}).get("name") or "").strip()
    witnesses = []
    for actor in (request.get("nearby_entities") or [])[:40]:
        if not isinstance(actor, dict) or str(actor.get("type") or "").casefold() != "npc":
            continue
        sight, detect = actor.get("line_of_sight") or {}, actor.get("detection") or {}
        hp = ((actor.get("stats") or {}).get("health") or {}).get("current")
        if (sight.get("visible") is True and detect.get("detected") is True
                and isinstance(hp, (int,float)) and hp > 0 and actor.get("name")
                and isinstance(actor.get("distance"), (int,float)) and actor["distance"] <= 500):
            witnesses.append(str(actor["name"]))
    if player and witnesses:
        _world.engine().event(world_id, "room_visit",
                              {"who":player,"where":room,"text":f"{player} arrived in {room}","public":False}, witnesses)
    # Quest evidence is player state, never automatically assigned to any NPC as knowledge.
    db = open_db(world_id)
    if db:
        try:
            with db:
                cur = db.execute("""UPDATE custom_quests SET status='objective_met'
                    WHERE world_id=? AND status='active' AND location=? COLLATE NOCASE
                    AND quest_id GLOB 'grounded_service_*'""",(world_id,room))
                if cur.rowcount:
                    print(f"[GROUNDED SERVICE] Engine confirmed arrival in {room}")
        finally:
            db.close()
    return True

def handle_action_compression(api_key, model_name, world_id, act, custom_sys_prompt):
    if len(act.get("short_term", [])) >= 12:
        if background_should_wait():
            return

        p_name, p_race, p_gender, p_class, p_factions = load_player_status_from_env_json(world_id)
        env_context = format_environment_context(world_id)
        
        quest_log = load_quest_log(world_id)
        narrator_mem = load_memory(world_id, "Narrator")
        state = load_dm_state(world_id)
        dm_title = state.get("archetype", "The Vvardenfell Chronicler")

        actions_to_compress = list(act.get("short_term", []))
        for _a in actions_to_compress[:-2]:
            heard_memory.remember(world_id, "player_actions", "said", "Player", str(_a), kind="event")
        prompt = prompt_generator.build_unified_action_compression_prompt(
            p_name, p_race, p_gender, p_class, p_factions, env_context, actions_to_compress,
            dm_title, state, quest_log.get("long_term_summary"), quest_log.get("intermediate_chunks"),
            narrator_mem.get("long_term_summary"), narrator_mem.get("intermediate_chunks")
        )
        prompt_generator.write_prompt_logic_info(world_id, "Unified Action Compression & DM Update", None, prompt)
        
        try:
            raw_reply = call_gemini_single_prompt(
                api_key,
                model_name,
                prompt,
                max_tokens=750,
                system_instruction="You are the master DM engine and campaign record-keeper for Morrowind. Output only a valid raw JSON object.",
                response_mime_type="application/json",
                should_stop=background_should_wait,
            )
        except StreamStopped:
            print("[AI CORE DM] Yielded DM pulse to active player conversation; will resume when idle.")
            return
        if raw_reply:
            u_data = extract_json_from_text(raw_reply)
            if u_data and isinstance(u_data, dict):
                # 1. Action Chunk Summary + World Chronicle
                chunk_summary = ""  # no AI summaries (user rule): ignored
                if chunk_summary:
                    clean_chunk = strip_memory_markdown(clean_utf8_to_ansi(chunk_summary))
                    act["intermediate_chunks"].append(clean_chunk)
                    dm_director.record_world_chronicle(world_id, clean_chunk, scope="regional")
                    dm_director.update_player_legend(world_id, deed=clean_chunk)
                    
                # 2. DM Persona Evolution
                new_archetype = u_data.get("dm_archetype")
                new_mood = u_data.get("dm_mood")
                new_notes = u_data.get("dm_notes")
                if new_archetype or new_mood or new_notes:
                    if new_archetype:
                        state["archetype"] = new_archetype
                    if new_mood:
                        state["mood"] = new_mood
                    if new_notes:
                        state["notes"] = new_notes
                    save_dm_state(world_id, state)
                    
                # 3. Quest Journal Entry
                journal_entry = ""  # no AI summaries (user rule): ignored
                if journal_entry:
                    clean_entry = strip_memory_markdown(clean_utf8_to_ansi(journal_entry))
                    if clean_entry:
                        quest_log["short_term"].append(f"Journal: {clean_entry}")
                        compress_quest_log(api_key, model_name, world_id, quest_log)
                        save_quest_log(world_id, quest_log)
                        print(f"[AI CORE JOURNAL] Recorded custom quest path: {clean_entry}")

                organic_quest = u_data.get("organic_quest")
                if isinstance(organic_quest, dict):
                    try:
                        quest_id = persist_organic_quest_seed(world_id, organic_quest)
                        if quest_id:
                            print(f"[AI CORE QUEST] Stored organic quest seed '{quest_id}'.")
                    except Exception as quest_error:
                        print(f"[AI CORE QUEST] Failed to store organic quest seed: {quest_error}")
                        
                # 4. DM Internal Campaign Thought
                dm_thought = ""  # no AI summaries (user rule): ignored
                if dm_thought:
                    clean_thought = strip_memory_markdown(clean_utf8_to_ansi(dm_thought))
                    if clean_thought:
                        narrator_mem["short_term"].append({"role": "model", "text": f"DM Chronicle Thought: {clean_thought}"})
                        handle_compression(api_key, model_name, world_id, "Narrator", narrator_mem, True)
                        save_memory(world_id, "Narrator", narrator_mem)
                        print(f"[AI CORE NARRATOR] Recorded DM internal thought: {clean_thought}")
            else:
                print(f"[AI CORE ERROR] Failed to parse unified action compression JSON. Raw: {raw_reply}")

            # Keep the last 2 actions as rolling short-term continuity after successful compression
            act["short_term"] = actions_to_compress[-2:]
        else:
            # Provider unavailable: keep bounded recent actions without losing everything
            if len(act["short_term"]) > 30:
                act["short_term"] = act["short_term"][-30:]
            return
            
        if False:  # no AI summaries (user rule): mega action summary removed
            try:
                prompt_m = prompt_generator.build_mega_action_compression_prompt(p_name, p_race, p_gender, p_class, p_factions, act.get('long_term_summary', ''), act["intermediate_chunks"])
                prompt_generator.write_prompt_logic_info(world_id, "Mega Action Log Compression", None, prompt_m)
                mega_summary = call_gemini_single_prompt(api_key, model_name, prompt_m, should_stop=background_should_wait)
                if mega_summary:
                    act["long_term_summary"] = mega_summary
                    act["intermediate_chunks"] = []
            except StreamStopped:
                pass

def handle_compression(api_key, model_name, world_id, entity_id, mem, is_narrator):
    short_term_threshold = 12
    intermediate_threshold = 8
    
    if len(mem.get("short_term", [])) >= short_term_threshold:
        if background_should_wait():
            return

        # Keep the last 4 messages intact for immediate conversational continuity while compressing older turns
        if is_narrator:
            to_compress = list(mem["short_term"])
            tail_keep = []
        else:
            to_compress = list(mem["short_term"][:-4]) if len(mem["short_term"]) > 6 else list(mem["short_term"])
            tail_keep = list(mem["short_term"][-4:]) if len(mem["short_term"]) > 6 else list(mem["short_term"][-2:])

        # No AI summaries. NPC words are already in the permanent log (heard_memory, via save_memory);
        # the narrator's dropped entries are logged verbatim here before the trim.
        if is_narrator:
            for _e in to_compress:
                _t = str(_e.get("text") or "") if isinstance(_e, dict) else str(_e)
                heard_memory.remember(world_id, "narrator_log", "said", "Narrator", _t, kind="narration")
        mem["short_term"] = tail_keep
        return
        prompt = prompt_generator.build_short_term_compression_prompt(entity_id, is_narrator, to_compress)
        prompt_generator.write_prompt_logic_info(world_id, f"Short-term Memory Compression: {entity_id}", None, prompt)
        try:
            chunk_summary = call_gemini_single_prompt(api_key, model_name, prompt, should_stop=background_should_wait)
        except StreamStopped:
            print(f"[AI CORE MEMORY] Yielded compression for '{entity_id}' to active player conversation.")
            return
        if not chunk_summary:
            return
        mem["intermediate_chunks"].append(strip_memory_markdown(clean_utf8_to_ansi(chunk_summary)))
        mem["short_term"] = tail_keep
            
        # Distill relationship facts into permanent_entries so key promises & impressions are never forgotten
        if not is_narrator and mem.get("intermediate_chunks"):
            try:
                prompt_d = prompt_generator.build_distill_relationship_prompt(entity_id, mem.get('long_term_summary', ''), mem["intermediate_chunks"][-4:])
                prompt_generator.write_prompt_logic_info(world_id, f"Relationship Fact Distillation: {entity_id}", None, prompt_d)
                distilled = call_gemini_single_prompt(api_key, model_name, prompt_d, should_stop=background_should_wait)
                if distilled:
                    for line in distilled.split("\n"):
                        line = line.strip()
                        if line.startswith(("- ", "* ")):
                            line = line[2:].strip()
                        if line:
                            dm_director.append_permanent_memory(mem, line, max_entries=100)
            except StreamStopped:
                return
            except Exception as e_distill:
                print(f"[AI CORE ERROR] Failed to distill relationship for {entity_id}: {e_distill}")
            
        if len(mem["intermediate_chunks"]) >= intermediate_threshold:
            try:
                if is_narrator:
                    prompt_p = prompt_generator.build_permanent_history_prompt(mem["intermediate_chunks"])
                    prompt_generator.write_prompt_logic_info(world_id, "Permanent Historical Entries Generation", None, prompt_p)
                    new_entries_str = call_gemini_single_prompt(api_key, model_name, prompt_p, should_stop=background_should_wait)
                    if new_entries_str:
                        for line in new_entries_str.split("\n"):
                            line = line.strip()
                            if line.startswith(("- ", "* ")):
                                line = line[2:].strip()
                            if line:
                                dm_director.append_permanent_memory(mem, line, max_entries=150)
                        mem["intermediate_chunks"] = []
                else:
                    prompt_r = prompt_generator.build_mega_relationship_prompt(entity_id, mem.get('long_term_summary', ''), mem["intermediate_chunks"])
                    prompt_generator.write_prompt_logic_info(world_id, f"Mega Relationship Summary: {entity_id}", None, prompt_r)
                    mega_summary = call_gemini_single_prompt(api_key, model_name, prompt_r, should_stop=background_should_wait)
                    if mega_summary:
                        mem["long_term_summary"] = strip_memory_markdown(clean_utf8_to_ansi(mega_summary))
                        mem["intermediate_chunks"] = []
            except StreamStopped:
                pass

# Prompt functions moved to prompt_generator.py

def distribute_proximity_overhearing(world_id, nearby_entities, exclude_ids, dialogue_entry_text, max_dist=1200.0, event_desc=""):
    """
    Distributes an overheard dialogue event to all living NPCs / creatures within earshot.
    - exclude_ids: list or set of entity IDs / names (lowercased) that participated directly.
    - dialogue_entry_text: text to append to short_term memory.
    - max_dist: distance threshold in game units (default 1200 units ~ 20-25 meters).
    """
    if not nearby_entities or not isinstance(nearby_entities, list):
        return 0

    norm_excludes = {str(eid).strip().lower() for eid in exclude_ids if eid}
    norm_excludes.add("player")

    overheard_count = 0
    for ent in nearby_entities:
        if not isinstance(ent, dict):
            continue
        ent_id = str(ent.get("id") or ent.get("record_id") or "").strip()
        ent_name = str(ent.get("name") or ent_id).strip()
        if not ent_id:
            continue
        if ent_id.lower() in norm_excludes or ent_name.lower() in norm_excludes:
            continue

        ent_type = str(ent.get("type") or ent.get("entity_type") or "").lower()
        is_actor = "npc" in ent_type or "creature" in ent_type or (ent.get("stats") and isinstance(ent.get("stats"), dict))
        if not is_actor:
            continue

        dist = ent.get("distance")
        if dist is not None:
            try:
                dist = float(dist)
            except (ValueError, TypeError):
                dist = 9999.0
        else:
            prox = str(ent.get("proximity", "")).lower()
            dist = 200.0 if prox in ("immediate", "close") else (600.0 if prox in ("vicinity", "near") else 9999.0)

        if dist <= max_dist:
            try:
                b_mem = load_memory(world_id, ent_id)
                recent_texts = [m.get("text", "") for m in b_mem.get("short_term", [])[-4:]]
                if dialogue_entry_text not in recent_texts:
                    b_mem["short_term"].append({
                        "role": "user",
                        "text": dialogue_entry_text
                    })
                    if len(b_mem["short_term"]) > 30:
                        b_mem["short_term"] = b_mem["short_term"][-25:]
                    save_memory(world_id, ent_id, b_mem)
                    overheard_count += 1
            except Exception as e_mem:
                print(f"[AI PROXIMITY OVERHEAR ERROR] Failed to record overheard memory to '{ent_id}': {e_mem}")

    if overheard_count > 0 and event_desc:
        print(f"[AI PROXIMITY OVERHEAR] {overheard_count} nearby bystander(s) overheard: {event_desc}")
    return overheard_count

_player_memory_lock = threading.Lock()
_player_memory_condensing = set()   # (world_id, player_id) with a condensing thread running
PLAYER_MEMORY_CONDENSE_AT = 12      # same threshold as an NPC's short-term memory (handle_compression)
PLAYER_MEMORY_KEEP_RECENT = 4       # newest lines stay word for word, as for NPCs
PLAYER_MEMORY_STORY_AT = 8          # journal entries folded into the story so far, as for NPCs


def _condense_player_memory(api_key, model_name, world_id, player_id, p_name):
    """The player remembers like an NPC: older lines become a first-person journal entry, and journal entries become
    their story so far. Runs only in quiet moments (never while the player talks), merging with lines saved meanwhile."""
    key = (world_id, player_id)
    try:
        deadline = time.monotonic() + 1800
        while background_should_wait():
            if time.monotonic() > deadline:
                return
            time.sleep(5)
        with _player_memory_lock:
            mem = load_memory(world_id, player_id)
        lines = list(mem.get("short_term", []))
        if len(lines) < PLAYER_MEMORY_CONDENSE_AT:
            return
        head = lines[:-PLAYER_MEMORY_KEEP_RECENT]
        try:
            entry = call_gemini_single_prompt(api_key, model_name,
                                              prompt_generator.build_player_memory_entry_prompt(p_name, head),
                                              should_stop=background_should_wait)
        except StreamStopped:
            return  # the player started talking; the next saved line tries again
        entry = strip_memory_markdown(clean_utf8_to_ansi(entry or "")).strip()
        if not entry:
            return
        with _player_memory_lock:
            latest = load_memory(world_id, player_id)
            st = latest.get("short_term", [])
            latest["short_term"] = st[len(head):] if st[:len(head)] == head else [m for m in st if m not in head]
            latest["intermediate_chunks"].append(entry)
            save_memory(world_id, player_id, latest)
            chunks = list(latest["intermediate_chunks"])
            story = latest.get("long_term_summary", "")
        print(f"[AI CORE MEMORY] {p_name}'s own memory: {len(head)} lines kept as a journal entry.")
        if len(chunks) < PLAYER_MEMORY_STORY_AT:
            return
        try:
            new_story = call_gemini_single_prompt(api_key, model_name,
                                                  prompt_generator.build_player_story_prompt(p_name, story, chunks),
                                                  should_stop=background_should_wait)
        except StreamStopped:
            return
        new_story = strip_memory_markdown(clean_utf8_to_ansi(new_story or "")).strip()
        if not new_story:
            return
        with _player_memory_lock:
            latest = load_memory(world_id, player_id)
            latest["long_term_summary"] = new_story
            latest["intermediate_chunks"] = [c for c in latest["intermediate_chunks"] if c not in chunks]
            save_memory(world_id, player_id, latest)
        print(f"[AI CORE MEMORY] {p_name}'s own memory: story so far updated from {len(chunks)} journal entries.")
    except Exception as e:
        print(f"[AI CORE ERROR] Player memory condensing failed: {e}")
    finally:
        with _player_memory_lock:
            _player_memory_condensing.discard(key)


def save_player_dialogue_memory(world_id, p_name, entry_role, text, api_key=None, model_name=None):
    """
    Saves an interaction or overheard event into the player character's persistent memory.
    Given a model, older lines are later condensed into the player's own journal and story (as NPC memories are)
    instead of being dropped.
    """
    try:
        if not p_name or p_name.lower() in ("you", "the player"):
            try:
                p_name_env, _, _, _, _ = load_player_status_from_env_json(world_id)
                if p_name_env and p_name_env.lower() not in ("you", "the player"):
                    p_name = p_name_env
            except Exception:
                pass
        safe_pname = re.sub(r'[^a-zA-Z0-9_]', '_', p_name)
        player_id = f"player_{safe_pname}"
        with _player_memory_lock:
            p_mem = load_memory(world_id, player_id)
            recent_texts = [m.get("text", "") for m in p_mem.get("short_term", [])[-4:]]
            if text not in recent_texts:
                p_mem["short_term"].append({"role": entry_role, "text": text})
                # Safety net only: older lines are condensed into the player's journal long before this.
                if len(p_mem["short_term"]) > 120:
                    p_mem["short_term"] = p_mem["short_term"][-100:]
                save_memory(world_id, player_id, p_mem)
            backlog = len(p_mem["short_term"])
        if api_key is not None and model_name and backlog >= PLAYER_MEMORY_CONDENSE_AT:
            key = (world_id, player_id)
            with _player_memory_lock:
                if key in _player_memory_condensing:
                    return
                _player_memory_condensing.add(key)
            threading.Thread(target=_condense_player_memory, args=(api_key, model_name, world_id, player_id, p_name),
                             daemon=True, name="player-memory").start()
    except Exception as pe:
        print(f"[AI CORE ERROR] Failed to update player memory: {pe}")


def trigger_scribe_auto_narration(api_key, model_name, world_id, custom_sys_prompt):
    print("[AI SCRIBE AUTO] Triggering auto-narration at 20 actions milestone...")
    narrator_mem = load_memory(world_id, "Narrator")
    action_log = load_action_log(world_id)
    quest_log = load_quest_log(world_id)
    
    configs = prompt_generator.load_customization_files()
    dm_state = load_dm_state(world_id)
    try:
        player_status = load_player_status_from_env_json(world_id)
    except Exception:
        player_status = ("the player", "outlander", "adventurer", "none", "none")
    dm_prompt, dm_title = prompt_generator.get_dynamic_dm_prompt(world_id, dm_state, player_status, configs)
    print(f"[AI SCRIBE AUTO] Evolving DM Narrator personality selected: {dm_title}")
    
    env_context = format_environment_context(world_id)
    
    recent_events = "The player has performed several actions recently:\n"
    sz = len(action_log.get("intermediate_chunks", []))
    if sz >= 2:
        recent_events += f"- {action_log['intermediate_chunks'][-2]}\n"
        recent_events += f"- {action_log['intermediate_chunks'][-1]}\n"
    elif sz == 1:
        recent_events += f"- {action_log['intermediate_chunks'][0]}\n"
        
    narrator_mem["short_term"].append({"role": "user", "text": recent_events + "\nWrite the next entry in the chronicle based on these events and the environment."})
    
    # Search game database and custom lore for scribe context
    search_query = f"{env_context} {' '.join(action_log.get('short_term', []))}"
    db_ref_entries = search_game_database(world_id, search_query)
    custom_lore_entries = search_custom_lore(world_id, search_query)
    
    sys_prompt_str = prompt_generator.build_auto_narration_prompt(dm_prompt, custom_sys_prompt, quest_log, env_context, action_log, db_ref_entries, custom_lore_entries, configs)
    
    # Write prompt logic info
    prompt_generator.write_prompt_logic_info(world_id, sys_prompt_str, narrator_mem["short_term"], "Write the next entry in the chronicle based on these events and the environment.")
    
    print("[AI SCRIBE AUTO] Querying Gemini...")
    reply = call_gemini_api(api_key, model_name, sys_prompt_str, narrator_mem["short_term"])
    reply = clean_utf8_to_ansi(reply)
    
    # Remove the temporary user prompt entry to keep narrator memory clean
    if narrator_mem["short_term"]:
        narrator_mem["short_term"].pop()
        
    if not reply:
        return
        
    print(f"[AI SCRIBE AUTO] Narrative generated: {reply}")
    clean_reply = strip_memory_markdown(reply.strip())
    
    narrator_mem["short_term"].append({"role": "model", "text": clean_reply})
    handle_compression(api_key, model_name, world_id, "Narrator", narrator_mem, True)
    save_memory(world_id, "Narrator", narrator_mem)


def _evaluate_listen_player_perception(participants, request_data, world_id):
    """Determine 3-tier player perception for overheard/radiant conversations.

    Tier 1: Any participant has BOTH live LOS AND live detection -> player_can_be_included = True.
    Tier 2: Out of sight / undetected NOW, BUT one or more speakers detected the player
            recently (<=180s) in this same cell -> EAVESDROP PRIVACY (cannot see or address
            the player, but remember someone passed through the building/area moments ago).
    Tier 3: Out of sight / undetected NOW and NOT recently detected -> STRICT PRIVACY.
    """
    env_nearby = []
    env_player = {}
    env_cell = ""
    try:
        env_p = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_p):
            with open(env_p, "r", encoding="utf-8") as ef:
                ed = json.load(ef)
                env_nearby = ed.get("nearby_entities") or []
                env_player = ed.get("player") or {}
                env_cell = str(ed.get("active_cell") or "").strip()
    except Exception as e:
        print(f"[AI CORE LISTEN] Stealth env load fallback: {e}")

    req_nearby = request_data.get("nearby_entities") or []
    nearby_pool = req_nearby if req_nearby else env_nearby
    p_data = request_data.get("player_data") or env_player or {}
    p_skills = p_data.get("skills") or {}
    sneak_val = int(p_skills.get("Sneak") or p_skills.get("sneak") or 5)
    active_cell = str(request_data.get("active_cell") or p_data.get("cell") or env_cell or "").strip()

    def _find_nearby_match(pid, pname, p_inst=""):
        pid_l = str(pid or "").strip().lower()
        pid_base = pid_l.split("#", 1)[0]
        p_inst_l = str(p_inst or "").strip().lower()
        pname_l = str(pname or "").strip().lower()
        fallback = None
        for ent in nearby_pool:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("id") or "").strip().lower()
            e_inst = str(ent.get("instance_id") or "").strip().lower()
            e_key = f"{eid}#{e_inst}" if (eid and e_inst and "#" not in eid) else eid
            ename = str(ent.get("name") or "").strip().lower()
            if pid_l and (eid == pid_l or e_key == pid_l):
                return ent
            if p_inst_l and e_inst and e_inst == p_inst_l and pid_base and eid.split("#", 1)[0] == pid_base:
                return ent
            if fallback is None and ((pid_base and eid == pid_base and not p_inst_l) or (pname_l and ename == pname_l)):
                fallback = ent
        return fallback

    min_d = 9999
    any_los = False
    any_detected = False
    any_both = False
    saw_explicit_perception = False

    for p_obj in participants:
        pid = p_obj.get("id")
        pname = p_obj.get("name")
        p_inst = p_obj.get("instance_id") or ""
        ent = _find_nearby_match(pid, pname, p_inst)

        dist = p_obj.get("distance_to_player")
        if dist is None and ent is not None:
            dist = ent.get("distance")
        if dist is not None:
            try:
                min_d = min(min_d, int(float(dist)))
            except (TypeError, ValueError):
                pass

        los_val = p_obj.get("los_to_player")
        if los_val is None and ent is not None:
            los_obj = ent.get("line_of_sight")
            if isinstance(los_obj, dict) and los_obj.get("available"):
                los_val = los_obj.get("visible")

        det_val = p_obj.get("detected_player")
        if det_val is None and ent is not None:
            det_obj = ent.get("detection")
            if isinstance(det_obj, dict) and det_obj.get("available"):
                det_val = det_obj.get("detected")

        if los_val is not None or det_val is not None:
            saw_explicit_perception = True
            has_los = (los_val is True)
            has_det = (det_val is True)
            if has_los:
                any_los = True
            if has_det:
                any_detected = True
            if has_los and has_det:
                any_both = True

    if not saw_explicit_perception:
        # Conservative fallback when telemetry lacks LOS/detection: never include the player unless very close & unsneaking.
        any_los = False
        any_detected = False
        any_both = False

    player_can_be_included = bool(any_both)
    recent_witnesses = []
    recently_detected = False

    if not player_can_be_included:
        recent_witnesses, witness_meta = get_recently_detected_speakers(world_id, participants, active_cell)
        recently_detected = bool(recent_witnesses)
        reason = "no line of sight" if not any_los else "player is undetected"
        if recently_detected:
            w_list = ", ".join(recent_witnesses[:4])
            seen_race = str(witness_meta.get("player_race") or "").strip()
            traveler_desc = f"a {seen_race} traveler" if seen_race else "someone"
            where_desc = active_cell or "this area"
            stealth_context = (
                f"EAVESDROP PRIVACY ({reason} right now, ~{min_d} units away, Sneak {sneak_val}, recently spotted by {w_list}): "
                "None of the speakers can see the player right now, and they MUST NOT greet, address, glance at, "
                "or speak to the player, nor assume anyone is actively listening. "
                f"However, {w_list} saw {traveler_desc} in {where_desc} just moments ago—so they know someone may still be "
                "in the building or nearby area and may naturally keep their voices low or stay cautious about what they say."
            )
        else:
            stealth_context = (
                f"STRICT PRIVACY ({reason}, ~{min_d} units away, Sneak {sneak_val}): "
                "None of the speakers have both line of sight to the player and detection of the player. "
                "The player CANNOT be included in this conversation. NEVER mention, notice, greet, glance at, "
                "or refer to the player, an 'outlander', or any 'newcomer'. Speak exclusively with each other in complete privacy."
            )
    elif min_d <= 260 and sneak_val < 30:
        stealth_context = (
            f"The player is standing openly in direct line of sight and detected only {min_d} units away. "
            "The speakers remain focused on their own conversation, though they may naturally lower their voices "
            "or wrap up private remarks ('Hush, we have company...') without turning hostile. The player can hear every word: never talk about them in the third person ('he', 'she', 'this traveler', 'that stranger') or remark on them while they stand within earshot."
        )
    else:
        stealth_context = (
            f"Someone is visible across the room ({min_d} units away), not part of this group. "
            "The speakers remain focused exclusively on each other and their own affairs. The player can hear every word: never talk about them in the third person ('he', 'she', 'this traveler', 'that stranger') or remark on them while they stand within earshot."
        )

    return {
        "min_distance": min_d,
        "explicit_perception": saw_explicit_perception,  # npc-engine: telemetry present or missing
        "any_los": any_los,
        "any_detected": any_detected,
        "player_can_be_included": player_can_be_included,
        "recently_detected": recently_detected,
        "recent_witnesses": recent_witnesses,
        "stealth_context": stealth_context,
    }


def _build_lean_listen_env_context(world_id, active_cell, participants, player_can_be_included, recent_witnesses=None):
    """Build a compact cell & time summary for multi-NPC listening without dumping player inventory/stats."""
    lines = [f"- **Location**: {active_cell or 'Vvardenfell'}"]
    try:
        env_p = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_p):
            with open(env_p, "r", encoding="utf-8") as ef:
                ed = json.load(ef)
                w = ed.get("weather") or ed.get("world", {}).get("weather")
                t = ed.get("game_time") or ed.get("time") or ed.get("world", {}).get("time")
                if w:
                    lines.append(f"- **Weather**: {w}")
                if t:
                    lines.append(f"- **Time**: {t}")
    except Exception:
        pass
    present_names = [str(p.get("name") or p.get("id") or "Resident") for p in participants]
    lines.append(f"- **Speakers Present Together**: {', '.join(present_names)}")
    role_bits = []
    for p in participants:
        nm = str(p.get("name") or p.get("id") or "")
        m = re.search(r"\(([^)]+)\)\s*$", nm)
        bits = [b for b in (m.group(1) if m else "", p.get("class"), p.get("faction")) if b and str(b).strip()]
        if nm and bits:
            role_bits.append(f"{nm.split(' (')[0]} is a {', '.join(dict.fromkeys(str(b) for b in bits))}")
    if role_bits:
        lines.append(f"- **Who They Are**: {'; '.join(role_bits)}. Their talk fits this role and this place.")
    lines.append(f"- **What They Are Doing**: standing together here at {active_cell or PROFILE.default_region}, talking.")
    if not player_can_be_included:
        if recent_witnesses:
            lines.append(
                f"- **Player Presence**: Out of sight right now (eavesdropping), though recently spotted in this area by {', '.join(recent_witnesses[:4])} — do NOT greet or speak to the player."
            )
        else:
            lines.append("- **Player Presence**: Not visible / undetected — strictly excluded from this scene.")
    return "\n".join(lines)



def _npc_scene_place(world_id, participants, active_cell):
    """Where the talking NPCs stand, told the way a local would: 'in the wilds northwest of Riverwood
    (a settlement), toward Bleak Falls Barrow (a ruin)'. Uses the NPCs' own positions from the pose feed (they
    stand still while talking, so it never goes stale) and the named map markers of the player's load order."""
    try:
        import math as _m
        lm_mod = _live_map_module() if "_live_map_module" in globals() else __import__("sentient_core.live_map", fromlist=["x"])
        paths = []
        try:
            paths.append(os.path.join(os.path.dirname(get_world_dir(world_id)), ".live_pose.json"))
        except Exception as dir_err:
            print(f"[AI CORE ERROR] Scene place: no world folder for {world_id}: {dir_err}")
        if "_LIVE_MAP_DATA" in globals():
            paths.append(os.path.join(str(globals()["_LIVE_MAP_DATA"]), "worlds", ".live_pose.json"))
        data = {}
        for pth in paths:
            if os.path.isfile(pth):
                data = lm_mod.read_pose(__import__("pathlib").Path(pth)) or {}
                if data:
                    break
        pose = data.get("pose") if isinstance(data.get("pose"), dict) else None
        if not pose or pose.get("interior"):
            return ""
        want_ids, want_names = set(), set()
        for p in participants or []:
            if not isinstance(p, dict):
                continue
            for k in ("raw_id", "id", "instance_id", "ref_id", "refId"):
                v = str(p.get(k) or "").split("#", 1)[0].strip().lower().replace("0x", "")
                if v:
                    want_ids.add(v.lstrip("0") or "0")
            for k in ("raw_name", "name"):
                v = str(p.get(k) or "").strip().lower()
                if v:
                    want_names.add(v)
        pts = []
        for a in data.get("actors") or []:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or "").lower().replace("0x", "").lstrip("0") or "0"
            if aid in want_ids or str(a.get("name") or "").strip().lower() in want_names:
                try:
                    pts.append((float(a["x"]), float(a["y"])))
                except (KeyError, TypeError, ValueError):
                    pass
        if not pts:
            pts = [(float(pose["x"]), float(pose["y"]))]
        x = sum(p[0] for p in pts) / len(pts)
        y = sum(p[1] for p in pts) / len(pts)
        lm = _live_map()
        wid = lm._world_for(pose) if hasattr(lm, "_world_for") else None
        marks = lm.markers(wid) if wid is not None else lm.markers()
        marks = sorted((m for m in marks if m.get("name")), key=lambda m: _m.hypot(m["x"] - x, m["y"] - y))
        if not marks:
            return ""

        def _kind(m):
            k = str(m.get("type") or "").strip().lower().replace("_", " ")
            return f" ({'an' if k[:1] in 'aeiou' else 'a'} {k})" if k else ""

        def _dir(m):
            ang = _m.degrees(_m.atan2(y - m["y"], x - m["x"]))  # +y is north in every Bethesda world
            names = ["east", "northeast", "north", "northwest", "west", "southwest", "south", "southeast"]
            return names[int(((ang + 22.5) % 360) // 45)]

        m1 = marks[0]
        d1 = _m.hypot(m1["x"] - x, m1["y"] - y)
        if d1 <= 2500:
            text = f"at {m1['name']}{_kind(m1)}"
        elif d1 <= 9000:
            text = f"just {_dir(m1)} of {m1['name']}{_kind(m1)}"
        elif d1 <= 30000:
            text = f"out in the open {_dir(m1)} of {m1['name']}{_kind(m1)}"
        else:
            text = f"in the wilds, a long way {_dir(m1)} of {m1['name']}{_kind(m1)}"
        if len(marks) > 1 and d1 > 2500:
            m2 = marks[1]
            if _m.hypot(m2["x"] - x, m2["y"] - y) <= max(9000, d1 * 1.6):
                text += f", toward {m2['name']}{_kind(m2)}"
        if m1["name"].lower() in str(active_cell or "").lower() and d1 <= 2500:
            return ""
        return text
    except Exception as _place_err:
        print(f"[AI CORE WARNING] NPC scene place failed: {_place_err}")
        return ""

_LOCAL_TRAVEL_PROMISE = re.compile(
    r"\b(?:i|we)(?:'ll|\s+(?:will|shall|must|am going to|are going to))\s+"
    r"(?:go|head|ride|walk|travel|leave|set off|make for|saddle|depart|send|dispatch)\b"
    r"|\blet(?:'s| us| me)\s+(?:go|head|ride|walk|travel|leave|set off|saddle|send|dispatch)\b",
    re.I,
)


def _local_talk_echo(say, delivered):
    words = re.findall(r"\w+", say.casefold())
    chunks = {tuple(words[i:i+6]) for i in range(max(0,len(words)-5))}
    for item in delivered[-5:]:
        other = re.findall(r"\w+", str(item.get("text") or "").casefold())
        if any(tuple(other[i:i+6]) in chunks for i in range(max(0,len(other)-5))):
            return True
    return False


def handle_listen_to_conversation(api_key, model_name, world_id, request_data, *, is_radiant=False):
    participants = [
        p for p in (request_data.get("participants", []) or [])
        if isinstance(p, dict) and str(p.get("id") or "").lower() != "player"
    ][:5]
    # CREATURE_SPEECH: creatures that may not talk never join an overheard or radiant scene.
    participants = gameplay.filter_speaking_actors(participants)
    raw_candidate_groups = request_data.get("candidate_groups")
    if isinstance(raw_candidate_groups, list):
        raw_candidate_groups = [
            gameplay.filter_speaking_actors(g) for g in raw_candidate_groups if isinstance(g, list)
        ]
    has_valid_candidate_group = isinstance(raw_candidate_groups, list) and any(
        isinstance(g, list) and sum(1 for p in g if isinstance(p, dict) and str(p.get("id") or "").lower() != "player") >= 2
        for g in raw_candidate_groups
    )
    if is_radiant and len(participants) < 2 and not has_valid_candidate_group:
        return json.dumps({"status": "skipped", "reason": "need_at_least_two"})
    if is_radiant and background_should_wait():
        return json.dumps({"status": "skipped", "reason": "player_busy"})
    acquired_radiant = False
    if is_radiant:
        acquired_radiant = _radiant_lock.acquire(blocking=False)
        if not acquired_radiant:
            return json.dumps({"status": "skipped", "reason": "already_running"})

    try:
        record_sightings_from_payload(world_id, request_data)
        active_cell = request_data.get("active_cell") or "the area"
        _scene_spot = _npc_scene_place(world_id, participants, active_cell)
        if _scene_spot:
            active_cell = f"{active_cell}, {_scene_spot}" if active_cell and active_cell != "the area" else _scene_spot
            request_data = {**request_data, "active_cell": active_cell}
        participants = [_resolve_actor_dict(world_id, p) for p in participants]
        if isinstance(raw_candidate_groups, list):
            raw_candidate_groups = [
                [_resolve_actor_dict(world_id, p) for p in grp if isinstance(p, dict)]
                for grp in raw_candidate_groups
                if isinstance(grp, list)
            ]
        raw_nearby = request_data.get("nearby_entities") or []
        nearby_entities = [
            _resolve_actor_dict(world_id, ent) if isinstance(ent, dict) and _nearby_actor_type(ent) else ent
            for ent in raw_nearby
        ]
        resolved_request_data = dict(request_data)
        resolved_request_data["participants"] = participants
        resolved_request_data["nearby_entities"] = nearby_entities
        if raw_candidate_groups is not None:
            resolved_request_data["candidate_groups"] = raw_candidate_groups

        raw_is_continue = (not is_radiant) and (str(request_data.get("is_continue") or "").strip().lower() == "true")
        try:
            raw_scene_round = int(request_data.get("scene_round") or 1)
        except (TypeError, ValueError):
            raw_scene_round = 1
        previous_participants = request_data.get("previous_participants")

        listen_mem = load_memory(world_id, "Listen_Session")
        initial_perception = _evaluate_listen_player_perception(participants, resolved_request_data, world_id)
        initial_perception = _presence_listen(initial_perception, participants, resolved_request_data)  # npc-engine: smart presence radius

        dm_weather = str(request_data.get("weather") or "").strip()
        dm_game_time = str(request_data.get("game_time") or "").strip()
        if not dm_weather or not dm_game_time:
            try:
                env_p = os.path.join(get_world_dir(world_id), "environment.json")
                if os.path.exists(env_p):
                    with open(env_p, "r", encoding="utf-8", errors="ignore") as ef:
                        ed = json.load(ef)
                        if isinstance(ed, dict):
                            if not dm_weather:
                                dm_weather = str(ed.get("weather") or (ed.get("world") or {}).get("weather") or "").strip()
                            if not dm_game_time:
                                dm_game_time = str(ed.get("game_time") or ed.get("time") or (ed.get("world") or {}).get("time") or "").strip()
            except Exception:
                pass

        # Cast from known actors and scene state without a model round trip.
        dm_scene = ({"mode":"conversation","participants":participants,"is_continue":False,
                     "scene_action":"new_scene","scene_round":1,"dm_source":"player_group"}
                    if request_data.get("open_mic_group") is True and len(participants) >= 2 else
                    dm_director.choose_listen_scene(
            world_id, participants, candidate_groups=raw_candidate_groups,
            nearby_entities=nearby_entities, previous_participants=previous_participants,
            active_cell=active_cell, is_continue=raw_is_continue, scene_round=raw_scene_round,
            is_radiant=is_radiant, player_can_be_included=initial_perception["player_can_be_included"],
            recently_detected_by=initial_perception.get("recent_witnesses") or [],
        ))

        if dm_scene.get("mode") == "bark" and not is_radiant:
            bark_actor = dm_scene.get("bark_actor") if isinstance(dm_scene.get("bark_actor"), dict) else {}
            bark_actor = _resolve_actor_dict(world_id, bark_actor)
            bark_npc_id = str(bark_actor.get("id") or bark_actor.get("npc_id") or "").strip()
            bark_npc_name = str(bark_actor.get("name") or bark_npc_id).strip()
            bark_los = bark_actor.get("los_to_player")
            bark_det = bark_actor.get("detected_player")
            bark_dist = bark_actor.get("distance_to_player")
            if bark_dist is None:
                bark_dist = bark_actor.get("distance")
            try:
                bark_dist_num = float(bark_dist) if bark_dist is not None else 9999.0
            except (TypeError, ValueError):
                bark_dist_num = 9999.0
            bark_mode = "pass_by" if (bark_los is True and bark_det is True and bark_dist_num <= 450.0) else "self"
            bark_req = {
                "command": "ambient_bark",
                "request_id": request_data.get("request_id") or f"dm_bark_{int(time.time() * 1000)}",
                "npc_id": bark_npc_id,
                "npc": bark_npc_name,
                "instance_id": bark_actor.get("instance_id") or "",
                "entity_type": bark_actor.get("type") or "NPC",
                "target_data": dict(bark_actor),
                "force_immediate": True,
                "_from_interactive_listen": True,
                "los_to_player": bark_los,
                "detected_player": bark_det,
                "distance_to_player": bark_dist,
                "bark_mode": bark_mode,
                "self_interlude": bark_mode == "self",
                "dm_cue": dm_scene.get("dm_beat") or "",
                "player_data": request_data.get("player_data") or {},
                "nearby_entities": nearby_entities,
                "active_cell": active_cell,
                "weather": dm_weather,
                "game_time": dm_game_time,
                "voice_enabled": request_data.get("voice_enabled", True),
            }
            bark_raw = handle_ambient_bark(api_key, model_name, world_id, bark_req)
            try:
                bark_res = json.loads(bark_raw)
            except Exception:
                bark_res = {}
            if isinstance(bark_res, dict) and bark_res.get("status") == "ok":
                print(
                    f"[AI CORE DM SCENE] action=bark round=0 cast=[{bark_npc_name}] "
                    f"source={dm_scene.get('dm_source', 'deterministic')}"
                )
                bark_res["scene_action"] = "bark"
                bark_res["scene_round"] = 0
                bark_res["active_speaker_ids"] = []
                return json.dumps(bark_res, ensure_ascii=False)
            # If bark was skipped (e.g. disabled), fall back gracefully to a fresh conversation scene
            fallback_cast = dm_scene.get("fallback_participants") or participants
            if not fallback_cast:
                return bark_raw
            dm_scene = {
                "mode": "conversation",
                "scene_action": "new_scene",
                "participants": list(fallback_cast)[:5],
                "bark_actor": None,
                "is_continue": False,
                "scene_round": 1,
                "dm_beat": dm_scene.get("dm_beat") or "",
                "dm_source": dm_scene.get("dm_source", "deterministic"),
            }

        participants = list(dm_scene.get("participants") or participants)[:5]
        if is_radiant:
            available = [str(len(group)) for group in (raw_candidate_groups or []) if group]
            print(f"[AI CORE DM CAST] viable candidate sizes={','.join(available) or 'none'}; chosen={len(participants)}")
        effective_is_continue = bool(dm_scene.get("is_continue", False))
        effective_scene_action = str(dm_scene.get("scene_action") or ("continue" if effective_is_continue else "new_scene"))
        effective_scene_round = int(dm_scene.get("scene_round") or 1)
        dm_beat = str(dm_scene.get("dm_beat") or "").strip()

        npc_names = []
        npc_ids = []
        if is_radiant and request_data.get("mwse_stage"):
            mw_ipc.emit_status({"mwse_cast": [
                {"id": p.get("raw_id") or p.get("id"), "name": p.get("raw_name") or p.get("name")}
                for p in participants
            ]})
        participant_sheets = []
        rel_entries = []
        participant_by_key = {}

        for p_obj in participants:
            p_id = p_obj.get("id")
            name = p_obj.get("name") or p_id
            p_type = p_obj.get("type", "NPC")
            canon_id = str(p_obj.get("raw_id") or str(p_id or "").split("#", 1)[0])
            canon_name = str(p_obj.get("raw_name") or name or "")
            canon = prompt_generator.get_canonical_npc_lore(canon_id, canon_name) or {}
            race = p_obj.get("race") or canon.get("race") or "Unknown"
            record_sex = _world.engine().adapter.record_sex(canon_id) if str(p_type).lower() == "npc" else ""
            if record_sex:
                p_obj["gender"] = record_sex
            gender = p_obj.get("gender") or canon.get("gender") or "Unknown"
            class_name = p_obj.get("class") or canon.get("class") or "Unknown"
            faction = p_obj.get("faction") or canon.get("faction") or "None"
            level = p_obj.get("level", 1)

            # Backfill canonical race/gender onto participant dict for accurate cloned voice routing
            if not p_obj.get("race") and race != "Unknown":
                p_obj["race"] = race
            if not p_obj.get("gender") and gender != "Unknown":
                p_obj["gender"] = gender

            if p_id:
                npc_ids.append(p_id)
                npc_names.append(name)
                participant_by_key[str(p_id).lower()] = p_obj
                if name:
                    participant_by_key[str(name).lower()] = p_obj
                p_mem = load_memory(world_id, p_id)
                sheet = f"### {name} ({p_type})\n- **Race/Gender/Class**: {race} {gender}, {class_name} (Lv {level})"
                if faction and faction != "None":
                    sheet += f" | **Faction**: {faction}"
                sheet += "\n"
                if canon.get("home_details"):
                    sheet += f"- **Identity & Role**: {canon['home_details']}\n"
                elif canon.get("residence"):
                    sheet += f"- **Residence**: {canon['residence']}\n"
                if canon.get("services"):
                    svcs = canon["services"]
                    svc_str = ", ".join(svcs) if isinstance(svcs, list) else str(svcs)
                    if svc_str:
                        sheet += f"- **Services**: {svc_str}\n"
                # Private canonical knowledge must be supplied to that speaker, not a shared fallback sheet.
                if canon.get("neighborhood_matrix"):
                    rel_entries.append(f"- {name}: {canon['neighborhood_matrix']}")
                # Actor memories are not copied into shared fallback sheets.
                participant_sheets.append(sheet)

        print(
            f"[AI CORE DM SCENE] action={effective_scene_action} round={effective_scene_round} "
            f"cast={npc_names} source={dm_scene.get('dm_source', 'deterministic')}"
        )

        perception = _evaluate_listen_player_perception(participants, resolved_request_data, world_id)
        perception = _presence_listen(perception, participants, resolved_request_data)  # npc-engine: smart presence radius
        stealth_context = perception["stealth_context"]
        player_can_be_included = perception["player_can_be_included"]
        recent_witnesses = perception.get("recent_witnesses") or []

        is_continue = effective_is_continue
        custom_sys_prompt = request_data.get("system_prompt", "")

        action_log = load_action_log(world_id)
        quest_log = load_quest_log(world_id)

        if not is_continue:
            listen_mem["short_term"] = []
        if is_continue:
            listen_nudge = "Continue the scene natively following the Game Master direction. Deepen, escalate, or twist the moment—do NOT repeat or rephrase previous dialogue."
        else:
            listen_nudge = "Begin the scene natively mid-conversation following the Game Master direction. Jump straight into vivid, grounded Third Era dialogue."
            _said = [d['text'] for d in _PAIR_RECENT_LINES.get((str(world_id), tuple(sorted(str(x).lower() for x in npc_ids if x))), [])[-6:] if d.get('text')]
            if _said:
                listen_nudge += " These two have talked here before. Pick a different subject from last time and open with fresh wording. Do not quote anything from earlier scenes."
        listen_mem["short_term"].append({"role": "user", "text": listen_nudge})

        # The game chooses a grounded opening; the model directs each turn as it speaks.
        _player_line = str(request_data.get("player_utterance") or "").strip()
        _presence_now = (perception or {}).get("presence") or ""
        inline_enabled = len(participants) >= 2
        cloud_scene = inline_enabled and LLM_CONFIG.get("provider") in ("openrouter", "gemini")
        cloud_player_group = bool(cloud_scene and _player_line)
        adaptive = inline_enabled and not _player_line and not cloud_scene
        if adaptive:
            request_data = {**request_data, "_inline_adaptive": True}
        inline_key = inline_director.key(world_id, active_cell, participants)
        inline_cast = tuple(str(p.get("name") or p.get("id") or "") for p in participants)
        inline_story = None
        _recent_said = [d['text'] for d in _PAIR_RECENT_LINES.get((str(world_id), tuple(sorted(str(x).lower() for x in npc_ids if x))), [])[-6:]
                        if d.get('text')] + _world_scene_history(listen_mem, is_continue)
        try:
            _w_options = _world.scene_options(world_id, participants, request_data, _presence_now,
                                              player_text=_player_line, is_continue=is_continue, place=active_cell,
                                              quotes=_world.quotes_for(world_id, participants, active_cell))
            grounded = next((opt["topic"] for opt in _w_options
                             if opt.get("topic", {}).get("data", {}).get("grounded_room")), None)
            continued = next((opt["topic"] for opt in _w_options
                              if opt.get("topic", {}).get("data", {}).get("continue")), None)
            # An old model-authored exchange or the feud it invented is not evidence.
            world_state = _world.engine().world(world_id)
            def evidenced(topic):
                if not topic or topic.get("kind") in ("exchange", "new_story"):
                    return False
                if topic.get("fact") or topic.get("thread"):
                    source = world_state.facts.get(topic.get("fact"))
                    return source is not None and source.kind not in ("story", "thread")
                return bool(topic.get("fact") or topic.get("data", {}).get("grounded_room") or topic.get("data", {}).get("grounded_role")
                            or topic.get("kind") in ("player_joined", "solo", "creature", "family")
                               and not (cloud_scene and topic.get("kind") == "family"))
            allowed = [opt for opt in _w_options if evidenced(opt.get("topic"))]
            if continued and continued.get("data", {}).get("grounded_room"):
                continued = None
            fresh = [opt for opt in allowed if not opt.get("topic", {}).get("data", {}).get("continue")]
            observed = [opt for opt in fresh if opt.get("topic", {}).get("fact")]
            choice = ((continued if evidenced(continued) else None)
                      or (inline_director.choose(observed) if observed else None)
                      or grounded or inline_director.choose(fresh))
            pending_story = None
            if choice is None and inline_enabled:
                return json.dumps({"status":"skipped", "done":True, "reason":"no_grounded_topic"})
            _world_plan = _world_listen_plan(
                world_id, participants, request_data, perception,
                (min(5, len(participants)) if cloud_player_group else 6) if cloud_scene else
                ((6 if choice and choice.get("data",{}).get("grounded_role") else 12) if adaptive else (min(5, len(participants)) if _player_line else 2)),
                _player_line, is_continue, active_cell, choice=choice, story=pending_story,
            )
        except Exception as _w_err:
            _world.we.log_error("world scene plan", _w_err)
            return json.dumps({"status": "error", "done": True, "error": f"World Engine: {_w_err}",
                               "reason": "world_engine_failed"})
        _w_sys, _w_user = _world_plan.whole()
        static_scene = bool(_world_plan.topic.data.get("grounded_room") or _world_plan.topic.data.get("grounded_role"))
        checked_cloud_scene = bool(cloud_scene and (static_scene or cloud_player_group))
        if cloud_player_group:
            group_cards = _open_mic_group_evidence(_world.engine().adapter, participants, active_cell, _player_line)
            _w_sys += ("\n## Player addressing this group\n"
                       "Answer the player first, in character and using complete thoughts. Each actor addresses the "
                       "same question; disagreement can be an opinion, not a new event. The utterance establishes "
                       "only what was said, not that its claims are true. Current locations, actions, what someone saw, "
                       "permission and ownership cannot be inferred from a reference or name. When not established, "
                       "say what you do not know instead of asserting or contradicting it. Never invent player speech.\n"
                       + "\n".join(group_cards))
        separate_scene = bool(static_scene or cloud_player_group or (cloud_scene and not is_continue))
        if cloud_scene and static_scene:
            _w_user += "\n" + _static_scene_addressee_prompt(_world_plan)
        if separate_scene:
            # A new premise must not inherit generated lore or old directions as evidence.
            listen_mem["short_term"] = [{"role": "user", "text": _w_user}]
        else:
            if _recent_said and not is_continue:
                _w_user = ("Earlier remarks (only what was said, never game evidence):\n"
                           + "\n".join(_recent_said[-6:]) + "\n\n" + _w_user)
            listen_mem["short_term"][-1] = {"role": "user", "text": _w_user}
        if _world_plan is None:  # world-engine: the old scene sheet only when the world has no plan
            configs = prompt_generator.load_customization_files()
            env_context = _build_lean_listen_env_context(
                world_id, active_cell, participants, player_can_be_included, recent_witnesses=recent_witnesses
            )
            participant_relationships = "\n".join(rel_entries) if rel_entries else None

            # No audience-proof metadata on raw database/custom search hits. A
            # name match is not evidence everyone knows the record. Keep local
            # observed context and actor-specific facts via the existing planner.
            db_ref_entries, custom_lore_entries = [], []

            dm_listen_notes = dm_director.build_listen_dm_direction(
                world_id,
                active_cell,
                player_can_be_included,
                dm_beat=dm_beat,
                scene_action=effective_scene_action,
                recently_detected_by=recent_witnesses,
            )
            if dm_listen_notes:
                custom_sys_prompt = (f"{custom_sys_prompt}\n{dm_listen_notes}").strip() if custom_sys_prompt else dm_listen_notes

            sys_prompt_str = dialogue_context.build_listen_scene_prompt(
                npc_names=npc_names,
                participant_sheets=participant_sheets,
                is_continue=is_continue,
                custom_sys_prompt=custom_sys_prompt,
                action_log=None,
                quest_log=None,
                env_context=env_context,
                db_ref_entries=db_ref_entries,
                custom_lore_entries=custom_lore_entries,
                configs=configs,
                stealth_context=stealth_context,
                participant_relationships=participant_relationships,
            )
        else:
            sys_prompt_str = _w_sys

        if is_radiant and background_should_wait():
            return json.dumps({"status": "skipped", "reason": "player_busy"})

        req_id_base = str(request_data.get("request_id", ""))
        tts_on = bool(sentient_voice.VOICE_CONFIG.get("tts_enabled", False))
        streamed_out_lines = []
        voice_jobs = []
        voice_cancel = threading.Event()
        stream_sink = mw_ipc.capture_stream_sink()
        pipeline_voice = bool(inline_enabled and tts_on and stream_sink
                              and cloud_scene)
        pose_key = sanitize_world_id(world_id)
        initial_pose = _cloud_scene_cell.get(pose_key)

        def _scene_stopped():
            return ((is_radiant and background_should_wait())
                    or (cloud_scene and initial_pose is not None
                        and _cloud_scene_cell.get(pose_key) != initial_pose))

        def _scene_lines(raw, start):
            # Only an explicit, unique plan actor can authorize unlabelled speech.
            # Ambiguous or off-roster explicit labels are never guessed.
            if len(participants) < 4 or not _world_plan:
                yield from parse_multi_speaker_lines(raw, participants)
                return
            index = start
            for line in raw.splitlines():
                if not line.strip():
                    continue
                expected_id = None
                if index < len(_world_plan.moves):
                    label = _world_plan.label(_world_plan.moves[index].speaker)
                    matching = [p for p in participants if str(p.get("name") or p.get("id") or "").casefold() == label.casefold()
                                or str(p.get("id") or "").casefold() == label.casefold()]
                    if len(matching) == 1:
                        expected_id = matching[0].get("id")
                for item in parse_multi_speaker_lines(line, participants, unlabelled_speaker_id=expected_id):
                    index += 1
                    yield item

        def _synth_line_entry(line_item, idx):
            spk = line_item["speaker"]
            spk_id = line_item.get("speaker_id", "")
            race_val = line_item.get("race")
            gender_val = line_item.get("gender")
            p_match = participant_by_key.get(str(spk_id).lower()) or participant_by_key.get(str(spk).lower()) or {}
            p_match_stats = p_match.get("stats") if isinstance(p_match.get("stats"), dict) else {}
            p_etype = str(p_match.get("type") or p_match.get("entity_type") or "NPC").strip()
            p_ctype = str(p_match.get("creature_type") or p_match_stats.get("creature_type") or "").strip()
            is_p_creature = "creature" in p_etype.lower() or str(p_match.get("gender") or "").lower() == "creature"
            if not race_val or not gender_val or is_p_creature:
                canon_m = prompt_generator.get_canonical_npc_lore(str(spk_id or ""), str(spk or "")) or {}
                raw_r = race_val or p_match.get("race") or p_match_stats.get("race") or canon_m.get("race") or ""
                if is_p_creature:
                    race_val = _infer_actor_race(
                        str(p_match.get("raw_id") or spk_id or ""),
                        str(p_match.get("raw_name") or spk or ""),
                        raw_r,
                        "Creature",
                        creature_type=p_ctype,
                    )
                    gender_val = "creature"
                else:
                    race_val = raw_r or "dunmer"
                    gender_val = gender_val or p_match.get("gender") or p_match_stats.get("gender") or canon_m.get("gender") or "m"
            entry = {
                "speaker": spk,
                "speaker_id": spk_id,
                "text": line_item["text"],
            }
            if tts_on and line_item["text"]:
                try:
                    audio_vfs = sentient_voice.generate_npc_speech(
                        line_item["text"],
                        race=race_val,
                        gender=gender_val,
                        npc_name=spk,
                        creature_key=(str(p_match.get("raw_id") or spk_id) if is_p_creature else None),
                        creature_type=(p_ctype or None) if is_p_creature else None,
                        req_id=f"{req_id_base}_line_{idx}",
                    )
                    if audio_vfs:
                        entry["audio_file"] = audio_vfs
                        dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
                        if dur and dur > 0:
                            entry["audio_duration"] = dur
                except Exception as v_err:
                    print(f"[AI VOICE WARNING] Line {idx} TTS failed for '{spk}': {v_err}")
            return entry

        def _emit_voice_line(idx, entry):
            mw_ipc.emit_stream_sentence(
                idx, entry["speaker"], entry["text"], entry.get("audio_file"),
                entry.get("audio_duration"), speaker_id=entry.get("speaker_id") or None,
            )

        def _voice_and_send(item, idx, queued_at):
            if voice_cancel.is_set() or _scene_stopped():
                return None
            begin = time.perf_counter()
            entry = _synth_line_entry(item, idx)
            voiced = time.perf_counter()
            if voice_cancel.is_set() or _scene_stopped():
                return None
            mw_ipc.set_stream_sink(stream_sink)
            try:
                _emit_voice_line(idx, entry)
            finally:
                mw_ipc.set_stream_sink(None)
            print(f"[VOICE TIMING] line {idx+1}: queued {begin-queued_at:.2f}s, "
                  f"voice/audio prep {voiced-begin:.2f}s, IPC {time.perf_counter()-voiced:.2f}s")
            return entry

        def _drain_voice_jobs():
            completed = []
            for job in voice_jobs:
                while not voice_cancel.is_set():
                    if _scene_stopped() and not job.done():
                        voice_cancel.set()
                        break
                    try:
                        entry = job.result(timeout=.1)
                        if entry is not None:
                            completed.append(entry)
                        break
                    except FutureTimeout:
                        continue
                if voice_cancel.is_set():
                    if job.done() and not job.cancelled():
                        entry = job.result()
                        if entry is not None:
                            completed.append(entry)
                    else:
                        job.cancel()
            return completed

        grounded_cloud_lines = []
        def _on_listen_line(raw_line: str) -> None:
            if cloud_scene:
                if _scene_stopped():
                    raise StreamStopped()
                label, separator, say = raw_line.partition(":")
                limit_lines = grounded_cloud_lines if checked_cloud_scene else streamed_out_lines
                if not separator or not say.strip() or len(limit_lines) >= len(_world_plan.moves):
                    return
                expected_speaker = (_world_plan.label(_world_plan.moves[len(limit_lines)].speaker)
                                    if checked_cloud_scene else None)
                canonical = _resolve_cloud_scene_label(label, inline_cast, expected_speaker)
                if canonical is None:
                    return
                raw_line = canonical + ": " + say.strip()
            clean_raw = clean_utf8_to_ansi(raw_line)
            if not clean_raw:
                return
            parsed = _scene_lines(clean_raw, len(grounded_cloud_lines) if checked_cloud_scene else len(streamed_out_lines))
            for item in parsed:
                cleaned_text = clean_dialogue_text(item["text"], item["speaker"], world_id)
                if cleaned_text:
                    cleaned_text = lore_check.validate(cleaned_text, item["speaker"], world_id, request_data, active_cell)
                if not cleaned_text:
                    continue
                item = {**item, "text": cleaned_text}
                if checked_cloud_scene:
                    grounded_cloud_lines.append(item)
                    continue
                idx = len(streamed_out_lines)
                if pipeline_voice:
                    # The validated text becomes continuity immediately. Only
                    # the ordered voice worker sends frames, and persistence
                    # uses just the frames the worker completed.
                    streamed_out_lines.append({"speaker": item["speaker"], "text": item["text"],
                                               "speaker_id": item.get("speaker_id", "")})
                    voice_jobs.append(_mwse_scene_voice.submit(_voice_and_send, item, idx,
                                                              time.perf_counter()))
                else:
                    entry = _synth_line_entry(item, idx)
                    streamed_out_lines.append(entry)
                    _emit_voice_line(idx, entry)

        on_line_cb = _on_listen_line if LLM_CONFIG.get("provider") == "local" else None
        listen_started = time.perf_counter()

        try:
            if cloud_scene:
                print(f"[LISTEN TIMING] one cloud request for {len(_world_plan.moves)} planned turns")
                call_gemini_api(
                    api_key, model_name, sys_prompt_str, listen_mem["short_term"],
                    max_tokens=1000, fallback_model=None, on_line=_on_listen_line,
                    should_stop=_scene_stopped, single_attempt=True,
                )
                # Validate a complete record-only scene before any voice or memory commits.
                if checked_cloud_scene:
                    reason = _static_scene_rejection(grounded_cloud_lines, _recent_said, len(_world_plan.moves))
                    if not reason and static_scene:
                        reason = _static_scene_addressee_rejection(grounded_cloud_lines, _world_plan)
                        if reason and not _scene_stopped():
                            # Exactly one fresh scene retry on an attested address contradiction only.
                            # No first-attempt words reach HUD, voice, continuity or persistent memory.
                            print(f"[RPG SCENE ADDRESS RETRY] {active_cell}: {reason}; retrying once without class vocatives.")
                            grounded_cloud_lines.clear()
                            corrected_mem = [{"role": "user", "text": _w_user +
                                "\nCorrection: Write the entire scene fresh. Do not use class labels as direct forms of address. "
                                "Use the named recipient or omit direct address; follow each turn's exact recipient."}]
                            call_gemini_api(
                                api_key, model_name, sys_prompt_str, corrected_mem,
                                max_tokens=1000, fallback_model=None, on_line=_on_listen_line,
                                should_stop=_scene_stopped, single_attempt=True,
                            )
                            reason = _static_scene_rejection(grounded_cloud_lines, _recent_said, len(_world_plan.moves))
                            if not reason:
                                reason = _static_scene_addressee_rejection(grounded_cloud_lines, _world_plan)
                    if reason:
                        print(f"[RPG SCENE ERROR] {active_cell}: {reason}; scene not spoken or remembered.")
                        return json.dumps({"status":"error", "done":True, "reason":"ungrounded_scene", "error":reason})
                    for idx, item in enumerate(grounded_cloud_lines):
                        if _scene_stopped():
                            raise StreamStopped()
                        if pipeline_voice:
                            streamed_out_lines.append(item)
                            voice_jobs.append(_mwse_scene_voice.submit(_voice_and_send, item, idx, time.perf_counter()))
                        else:
                            entry = _synth_line_entry(item, idx)
                            streamed_out_lines.append(entry)
                            _emit_voice_line(idx, entry)
                reply = ""
            elif inline_enabled:
                reply = ""
                cue = ""
                local_talk = bool(_world_plan.topic.data.get("grounded_room"))
                horizon = max(4, len(inline_cast) + 1) if local_talk else len(_world_plan.moves)
                for idx, move in enumerate(_world_plan.moves[:horizon]):
                    if is_radiant and background_should_wait():
                        raise StreamStopped()
                    label = _world_plan.label(move.speaker)
                    prior = _world_scene_history(listen_mem, is_continue) if is_continue else []
                    sys_turn, step = _world_plan.line(idx, so_far=streamed_out_lines, history=prior)
                    # The cue can guide intent; it cannot turn dialogue into a lasting, invented event.
                    allow_story = False
                    schema = inline_director.response_schema(False, adaptive)
                    # It writes the sentence. The engine has supplied sources and a distinct actor intent.
                    if _world_plan.topic.data.get("grounded_room"):
                        step += "\nWrite in this actor's voice, not as a narrator. One or two sentences are enough; add a real contribution, not a recap."
                        if _world_plan.topic.data.get("local_destination"):
                            step += "\nNo NPC is being sent anywhere. A wish or a question is fine; do not promise to ride, leave, or dispatch anyone. Leave a possible opening for the player, not a declared quest."
                        if idx + 1 == horizon:
                            step += "\nClose the thought now. State a limit or a decision to leave it there, not another question or recap."
                    if streamed_out_lines and streamed_out_lines[-1]["speaker"].casefold() == label.casefold():
                        step += "\nYou last spoke; keep continuity and add only a necessary follow-up."
                    may_end = adaptive and inline_director.may_close(
                        streamed_out_lines + [{"speaker": label}], inline_cast, is_continue)
                    accepted = False
                    copied = False
                    for attempt in range(2):
                        started = time.perf_counter()
                        packed = call_gemini_api(
                            api_key, model_name, sys_turn,
                            [{"role": "user", "text": inline_director.prompt(
                                step, cue, inline_cast if allow_story else (), bool(attempt), copied,
                                may_end=may_end, adaptive=adaptive)}],
                            max_tokens=155 if _world_plan.topic.data.get("grounded_room") else 105, fallback_model=None,
                            response_mime_type="application/json",
                            response_schema=schema,
                            should_stop=background_should_wait if is_radiant else None,
                            ide_dialogue=True,
                        )
                        if is_radiant and background_should_wait():
                            raise StreamStopped()
                        try:
                            say, next_cue, proposal, end = inline_director.parse(packed or "", adaptive)
                            prefix, separator, spoken = say.partition(":")
                            if separator and prefix.strip().casefold() in {n.casefold() for n in inline_cast}:
                                if prefix.strip().casefold() != label.casefold():
                                    raise ValueError("reply named the wrong actor")
                                say = spoken.strip()
                            copied = inline_director.copied_dialogue(say, streamed_out_lines) or (
                                local_talk and _local_talk_echo(say, streamed_out_lines))
                            if (_world_plan.topic.data.get("local_destination")
                                    and _LOCAL_TRAVEL_PROMISE.search(say.replace("\u2019", "'"))
                                    and not re.search(r"\b(?:if|unless|would|wish)\b", say, re.I)):
                                raise ValueError("unbacked promise to travel or dispatch someone")
                            if not say or copied:
                                raise ValueError("empty speech or copied earlier dialogue")
                            _on_listen_line(f"{label}: {say}")
                            if len(streamed_out_lines) != idx + 1:
                                raise ValueError("dialogue validation rejected the line")
                        except (TypeError, ValueError) as exc:
                            print(f"[LISTEN TIMING] directed line {idx+1} rejected: {exc}")
                            if manual_line is not None:
                                break
                            continue
                        cue = next_cue
                        if allow_story:
                            inline_story = inline_director.validate_story(
                                proposal, inline_cast, _w_options, dm_director._DM_BIG_EVENT)
                        accepted = True
                        stage = "accepted text for" if pipeline_voice else "sent"
                        print(f"[LISTEN TIMING] {stage} inline-directed line {idx+1} in {time.perf_counter()-started:.2f}s")
                        break
                    if not accepted:
                        print(f"[LISTEN TIMING] stopped scene after two rejected replies for line {idx+1}")
                        break
                    if may_end and end and not say.rstrip().endswith("?") and inline_director.may_close(
                            streamed_out_lines, inline_cast, is_continue):
                        print(f"[LISTEN TIMING] director closed naturally after {len(streamed_out_lines)} spoken turns")
                        break
            else:
                call_kwargs = {
                    "max_tokens": 1000,  # longer speeches (user 2026-12-15)
                    "should_stop": background_should_wait if is_radiant else None,
                    "ide_dialogue": True,
                }
                if on_line_cb is not None:
                    call_kwargs["on_line"] = on_line_cb
                reply = call_gemini_api(
                    api_key,
                    model_name,
                    sys_prompt_str,
                    listen_mem["short_term"],
                    **call_kwargs,
                )
        except StreamStopped:
            voice_cancel.set()
            print("[AI CORE RADIANT] Yielded to player conversation.")
            if not streamed_out_lines:
                return json.dumps({"status": "skipped", "reason": "yielded_to_player"})
            reply = ""
        except BaseException:
            voice_cancel.set()
            raise
        finally:
            if pipeline_voice:
                streamed_out_lines[:] = _drain_voice_jobs()

        listen_elapsed = time.perf_counter() - listen_started
        reply = clean_utf8_to_ansi(reply)
        if streamed_out_lines:
            out_lines = streamed_out_lines
            reply = "\n".join(f"{item['speaker']}: {item['text']}" for item in out_lines)
        elif not reply:
            if is_radiant:
                return json.dumps({"status": "skipped", "reason": "empty_reply"})
            print(f"[AI CORE LISTEN ERROR] The model returned no dialogue for {', '.join(str(n) for n in npc_names) or 'the group'} "
                  f"after {listen_elapsed:.1f} s; nothing was said or remembered.")
            return json.dumps({"status": "error", "done": True, "reason": "empty_reply",
                               "error": "The model returned no dialogue for this conversation."})
        else:
            raw_lines = list(_scene_lines(reply, 0))
            lines = []
            for item in raw_lines:
                cleaned_line = clean_dialogue_text(item["text"], item["speaker"], world_id)
                if cleaned_line:
                    cleaned_line = lore_check.validate(cleaned_line, item["speaker"], world_id, request_data, active_cell)
                if cleaned_line:
                    lines.append({**item, "text": cleaned_line})
            if not lines:
                print(f"[AI CORE LISTEN ERROR] Every line the model wrote was rejected by the line cleaner "
                      f"({len(raw_lines)} parsed); nothing was said or remembered. The reply was: {reply[:300]!r}")
                if is_radiant:
                    return json.dumps({"status": "skipped", "reason": "no_usable_lines"})
                return json.dumps({"status": "error", "done": True, "reason": "no_usable_lines",
                                   "error": "Every line the model wrote for this conversation was rejected."})
            reply = "\n".join(f"{item['speaker']}: {item['text']}" for item in lines)
            out_lines = [_synth_line_entry(line_item, idx) for idx, line_item in enumerate(lines)]

        listen_mem["short_term"].append({"role": "model", "text": reply})
        if _world_plan is not None:  # world-engine: what was said changes the world
            _world_call("world consequences", _world_plan.delivered, out_lines)
        if len(listen_mem["short_term"]) > 12:
            listen_mem["short_term"] = listen_mem["short_term"][-12:]
        save_memory(world_id, "Listen_Session", listen_mem)

        part_ids = [p.get("id") for p in participants if p.get("id")]
        part_names = [p.get("name") or p.get("id") for p in participants if p.get("name") or p.get("id")]

        # Fast SQLite memory updates stay synchronous so joining immediately via K/V remembers everything;
        # slow LLM memory compression runs in the background so playback never stalls.
        compress_targets = []
        for p_obj in participants:
            p_id = p_obj.get("id")
            p_name = p_obj.get("name") or p_id
            if p_id:
                try:
                    other_names = [name for name in part_names if name.lower() != str(p_name).lower()]
                    with_whom = f" with {', '.join(other_names)}" if other_names else ""
                    npc_mem = load_memory(world_id, p_id)
                    npc_mem["short_term"].append({"role": "user", "text": f"Conversed{with_whom} in {active_cell} (Overheard discussion):\n{reply}"})
                    save_memory(world_id, p_id, npc_mem)
                    compress_targets.append((p_id, p_name, npc_mem))
                except Exception as e:
                    print(f"[AI CORE ERROR] Failed to save conversation log to participant {p_id} memory: {e}")

        if compress_targets:
            def _bg_compress_participants(targets_copy):
                for cid, cname, cmem in targets_copy:
                    try:
                        if background_should_wait():
                            break
                        handle_compression(api_key, model_name, world_id, cname, cmem, False)
                        save_memory(world_id, cid, cmem)
                    except Exception as comp_err:
                        print(f"[AI CORE WARNING] Background listen compression failed for {cid}: {comp_err}")
            threading.Thread(target=_bg_compress_participants, args=(compress_targets,), daemon=True).start()

        nearby_entities = request_data.get("nearby_entities") or []
        overhear_text = f"[Overheard {', '.join(part_names)} conversing nearby in {active_cell}]:\n{reply}"
        distribute_proximity_overhearing(
            world_id=world_id,
            nearby_entities=nearby_entities,
            exclude_ids=part_ids + part_names,
            dialogue_entry_text=overhear_text,
            max_dist=1200.0,
            event_desc=f"{', '.join(part_names)} conversing in {active_cell}"
        )

        try:
            p_name_env, _, _, _, _ = load_player_status_from_env_json(world_id)
        except Exception:
            p_name_env = "You"
        memory_event = (f"Spoke with {', '.join(part_names)}" if _player_line
                        else f"Eavesdropped on {', '.join(part_names)}")
        save_player_dialogue_memory(world_id, p_name_env, "user", f"[{memory_event} in {active_cell}]:\n{reply}",
                                    api_key=api_key, model_name=model_name)

        feed_heading = (
            f"Nearby ({' & '.join(part_names)}) [{listen_elapsed:.1f}s]:"
            if is_radiant
            else (f"Speaking with {' & '.join(part_names)} [{listen_elapsed:.1f}s]:"
                  if _player_line else f"Overheard {' and '.join(part_names)} [{listen_elapsed:.1f}s]:")
        )
        console.feed(feed_heading, "quiet")
        try:
            _rk = (str(world_id), tuple(sorted(str(x).lower() for x in npc_ids if x)))
            if len(_rk[1]) >= 2:
                _PAIR_RECENT_LINES[_rk] = (_PAIR_RECENT_LINES.get(_rk, []) + [{"text": f"{li['speaker']}: {li['text']}"} for li in out_lines])[-24:]
        except Exception as pair_err:
            print(f"[AI CORE ERROR] Pair line memory not stored: {pair_err}")
        for line_item in out_lines:
            console.feed(f"  {line_item['speaker']}: {line_item['text']}", "npc")

        res_dict = {
            "status": "ok",
            "done": True,
            "reply": reply,
            "lines": out_lines,
            "sentences": out_lines,
            "subtitle": {"speaker": out_lines[0]["speaker"], "text": out_lines[0]["text"]},
            "mode": "radiant" if is_radiant else "eavesdrop",
            "scene_action": effective_scene_action,
            "scene_round": effective_scene_round,
            "active_speaker_ids": npc_ids,
            "player_is_participant": False,
            "player_has_los": perception["any_los"],
            "player_detected": perception["any_detected"],
            "player_can_be_included": player_can_be_included,
            "player_recently_detected": perception.get("recently_detected", False),
            "recent_witnesses": perception.get("recent_witnesses", []),
        }
        if out_lines[0].get("audio_file"):
            res_dict["audio_file"] = out_lines[0]["audio_file"]
        if out_lines[0].get("audio_duration"):
            res_dict["audio_duration"] = out_lines[0]["audio_duration"]
        return json.dumps(res_dict)
    finally:
        if acquired_radiant:
            _radiant_lock.release()


def _split_self_interlude_reply(text):
    """Split complete replies on explicit numbering or the original line boundaries."""
    text = text.strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    markers = list(re.finditer(r"(?<!\S)([0-9]+)[.)][ \t]+", text))
    if not markers or markers[0].start() != 0:
        return lines, "lines"
    numbers = [int(mark.group(1)) for mark in markers]
    if numbers != list(range(1, len(numbers) + 1)):
        return [], "invalid numbering"
    pieces = [
        text[mark.end():markers[i + 1].start() if i + 1 < len(markers) else len(text)].strip()
        for i, mark in enumerate(markers)
    ]
    return pieces, "numbered"


def _render_self_interlude(beats, *, voice_enabled, should_stop, synthesize, duration_seconds):
    """Build a complete ordered payload, never a short or joined version of an interlude."""
    if len(beats) != 3:
        raise ValueError(f"expected 3 interlude replies, got {len(beats)}")
    lines = []
    for index, text in enumerate(beats, start=1):
        if should_stop():
            raise StreamStopped()
        line = {"text": text}
        if voice_enabled:
            path = synthesize(text, index)
            duration = duration_seconds(path) if path else None
            if not path or not duration or duration <= 0:
                raise RuntimeError(f"interlude voice {index}/3 was not generated with a usable duration")
            line.update(audio_file=path, audio_duration=duration)
        lines.append(line)
    if should_stop():
        raise StreamStopped()
    return lines


def _local_interlude_request(plan, display_name, npc_race, npc_class, active_cell, index, previous):
    # Keep actual scoped grounding; do not pass verbatim style quotes or a three-line instruction
    # to a single-line model call. This also avoids Qwen echoing an entire preceding paragraph.
    fact_prefix = f"- {display_name} speaks about:"
    facts = [line[len(fact_prefix):].strip() for line in plan.system.splitlines()
             if line.startswith(fact_prefix) and len(line.split()) <= 180]
    system = (f"You are {display_name}, {npc_race}, {npc_class}, in {active_cell}. "
              "Speak one natural private thought in Morrowind's voice. Nobody is addressed. "
              "Express an opinion grounded in verified work or facts, never claim an unobserved "
              "patient, illness, possession, assignment, past incident, or current activity. "
              "Do not address a listener, use second-person pronouns, recite lore, or use metaphors. "
              "Return JSON with say: exactly one complete sentence, 5 to 20 words.")
    if facts:
        system += " Verified role and permitted facts: " + " ".join(facts)
    directions = ("Name one practical standard you value in your trade or role.",
                  "State a separate practical difficulty in that trade or role, not a standard.",
                  "State a specific mistake you refuse to make in that trade or role.")
    unused = {"would", "should", "never", "about", "there", "their", "think", "still", "could", "always", "which"}
    prior_words = sorted({w.casefold() for text in previous for w in re.findall(r"[A-Za-z]{5,}", text)
                          if w.casefold() not in unused})
    user = directions[index-1] + " Avoid words and concepts already used: " + (", ".join(prior_words) or "none") + "."
    return system, user


def _private_bark_intent_rejection(text):
    """An automatic private thought is speech, never a newly assigned or promised game action."""
    low = str(text or "").casefold()
    if re.search(r"\b(?:you|your|yours|yourself)\b",low):
        return "private bark addressed a listener"
    if re.search(r"\b(?:i|we)\s+(?:will|shall|am going to|are going to|intend to|plan to)\b",low):
        return "private bark invented a future action or promise"
    if re.search(r"\b(?:i|we)\s+must\s+(?:bring|take|leave|give|fetch|deliver|repair|pay|carry|move|visit|dispatch|unlock)\b",low):
        return "private bark invented an assignment"
    return ""


def _local_interlude_text(raw, previous):
    try:
        obj = json.loads(raw or "")
    except (ValueError, TypeError):
        raise ValueError("not valid single-line JSON")
    if not isinstance(obj, dict) or set(obj) != {"say"} or not isinstance(obj["say"], str):
        raise ValueError("missing single say field")
    text = obj["say"].strip()
    if (not 5 <= len(text.split()) <= 20 or "\n" in text or "\r" in text or
            not text or text[-1] not in ".!?" or len(re.findall(r"[.!?](?:\s|$)", text)) != 1):
        raise ValueError("not one complete short sentence")
    reason = _private_bark_intent_rejection(text)
    if reason:
        raise ValueError(reason)
    if text.casefold() in {x.casefold() for x in previous} or _local_talk_echo(text, [{"text":x} for x in previous]):
        raise ValueError("repeats previous beat")
    return text


def handle_ambient_bark(api_key, model_name, world_id, request_data):
    """Generate a single brief ambient NPC bark (pass-by remark or private self-mutter)."""
    bark_setting = read_setting("AMBIENT_BARKS_ENABLED")
    if bark_setting is not None and str(bark_setting).strip().lower() in {"false", "0", "no", "off"}:
        return json.dumps({"status": "skipped", "reason": "disabled"})

    force_immediate = request_data.get("force_immediate") is True
    from_interactive_listen = request_data.get("_from_interactive_listen") is True
    min_blocking_interactive = 2 if from_interactive_listen else 1
    if not force_immediate and background_should_wait():
        return json.dumps({"status": "skipped", "reason": "player_busy"})
    if force_immediate:
        with active_interactive_lock:
            if active_interactive_count >= min_blocking_interactive:
                return json.dumps({"status": "skipped", "reason": "player_busy"})

    if not _radiant_lock.acquire(blocking=False):
        return json.dumps({"status": "skipped", "reason": "already_running"})

    try:
        record_sightings_from_payload(world_id, request_data)
        target_data = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else {}
        player_data = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
        nearby_entities = request_data.get("nearby_entities") if isinstance(request_data.get("nearby_entities"), list) else []

        raw_npc_id = str(request_data.get("npc_id") or target_data.get("id") or "").strip()
        raw_npc_name = str(request_data.get("npc") or target_data.get("raw_name") or target_data.get("name") or raw_npc_id).strip()
        if not raw_npc_id or raw_npc_id.lower() in {"player", "narrator"}:
            return json.dumps({"status": "skipped", "reason": "invalid_npc"})

        entity_type = str(request_data.get("entity_type") or target_data.get("type") or "NPC").strip() or "NPC"
        instance_id = str(request_data.get("instance_id") or target_data.get("instance_id") or "").strip()

        # Lightweight fallback from environment.json if world/player telemetry was omitted
        env_data = {}
        if not player_data or not request_data.get("weather") or not request_data.get("game_time") or not nearby_entities:
            try:
                env_p = os.path.join(get_world_dir(world_id), "environment.json")
                if os.path.exists(env_p):
                    with open(env_p, "r", encoding="utf-8", errors="ignore") as ef:
                        loaded_env = json.load(ef)
                        if isinstance(loaded_env, dict):
                            env_data = loaded_env
            except Exception:
                env_data = {}

        if not player_data and isinstance(env_data.get("player"), dict):
            player_data = env_data["player"]
        if not nearby_entities and isinstance(env_data.get("nearby_entities"), list):
            nearby_entities = env_data["nearby_entities"]

        # Match NPC in nearby_entities for fallback perception & stats (preferring exact instance_id)
        matched_ent = None
        raw_id_low = raw_npc_id.lower()
        raw_id_base = raw_id_low.split("#", 1)[0]
        raw_name_low = raw_npc_name.lower()
        inst_low = instance_id.lower()
        fallback_ent = None
        for ent in nearby_entities:
            if not isinstance(ent, dict):
                continue
            eid = str(ent.get("id") or "").strip().lower()
            e_inst = str(ent.get("instance_id") or "").strip().lower()
            e_key = f"{eid}#{e_inst}" if (eid and e_inst and "#" not in eid) else eid
            ename = str(ent.get("name") or "").strip().lower()
            if raw_id_low and (eid == raw_id_low or e_key == raw_id_low):
                matched_ent = ent
                break
            if inst_low and e_inst and e_inst == inst_low and eid.split("#", 1)[0] == raw_id_base:
                matched_ent = ent
                break
            if fallback_ent is None and ((raw_id_base and eid == raw_id_base and not inst_low) or (raw_name_low and ename == raw_name_low)):
                fallback_ent = ent
        if matched_ent is None:
            matched_ent = fallback_ent
        if not instance_id and isinstance(matched_ent, dict):
            instance_id = str(matched_ent.get("instance_id") or "").strip()

        ent_stats = (
            matched_ent.get("stats")
            if isinstance(matched_ent, dict) and isinstance(matched_ent.get("stats"), dict)
            else {}
        )
        npc_creature_type = str(
            target_data.get("creature_type")
            or (matched_ent.get("creature_type") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("creature_type")
            or ""
        ).strip()
        if not gameplay.creature_can_talk(
            entity_type=entity_type, record_id=raw_npc_id, name=raw_npc_name, creature_type=npc_creature_type
        ):
            return json.dumps({"status": "skipped", "reason": "creature_silent"})
        canon_entry = prompt_generator.get_canonical_npc_lore(raw_npc_id.split("#", 1)[0], raw_npc_name) or {}
        npc_race = _infer_actor_race(
            raw_npc_id,
            raw_npc_name,
            target_data.get("race")
            or (matched_ent.get("race") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("race")
            or canon_entry.get("race")
            or "",
            entity_type,
            creature_type=npc_creature_type,
        )
        npc_gender = str(
            target_data.get("gender")
            or (matched_ent.get("gender") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("gender")
            or canon_entry.get("gender")
            or ("creature" if "creature" in str(entity_type or "").lower() else "m")
        ).strip()
        npc_class = str(
            target_data.get("class")
            or (matched_ent.get("class") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("class")
            or canon_entry.get("class")
            or (npc_creature_type or "Creature" if "creature" in str(entity_type or "").lower() else "Citizen")
        ).strip()
        npc_faction = str(
            target_data.get("faction")
            or (matched_ent.get("faction") if isinstance(matched_ent, dict) else "")
            or ent_stats.get("faction")
            or canon_entry.get("faction")
            or ""
        ).strip()

        npc_id, display_name = _resolve_actor_identity(
            world_id,
            raw_npc_id,
            raw_npc_name,
            race=npc_race,
            gender=npc_gender,
            role=npc_class,
            entity_type=entity_type,
            instance_id=instance_id,
            creature_type=npc_creature_type,
        )
        npc_id_low = npc_id.lower()

        # Per-NPC cooldown check (manual [L] press with force_immediate bypasses cooldown)
        cooldown_key = (world_id, npc_id_low)
        now_mono = time.monotonic()
        if not force_immediate:
            with _ambient_bark_lock:
                last_ts = _ambient_bark_last.get(cooldown_key)
                if last_ts is not None and (now_mono - last_ts) < _AMBIENT_BARK_COOLDOWN_SECONDS:
                    return json.dumps({"status": "skipped", "reason": "cooldown"})

        active_cell = str(
            request_data.get("active_cell")
            or player_data.get("cell")
            or target_data.get("cell")
            or env_data.get("active_cell")
            or "Vvardenfell"
        ).strip()
        weather = request_data.get("weather") or player_data.get("weather") or env_data.get("weather") or ""
        game_time = request_data.get("game_time") or player_data.get("game_time") or env_data.get("game_time") or ""
        distance_to_player = request_data.get("distance_to_player")
        los_to_player = request_data.get("los_to_player")
        detected_player = request_data.get("detected_player")
        interlude = request_data.get("self_interlude") is True
        bark_mode = "self" if interlude else request_data.get("bark_mode")

        if distance_to_player is None and matched_ent is not None:
            distance_to_player = matched_ent.get("distance")

        # Strict Stealth & Line-of-Sight Enforcement:
        # An NPC may ONLY address the player if BOTH line-of-sight AND detection are True.
        if los_to_player is True:
            has_los = True
        elif los_to_player is False:
            has_los = False
        else:
            los_obj = matched_ent.get("line_of_sight") if isinstance(matched_ent, dict) else None
            has_los = bool(
                isinstance(los_obj, dict)
                and los_obj.get("available") is not False
                and (los_obj.get("visible") is True)
            )

        if detected_player is True:
            is_detected = True
        elif detected_player is False:
            is_detected = False
        else:
            det_obj = matched_ent.get("detection") if isinstance(matched_ent, dict) else None
            is_detected = bool(
                isinstance(det_obj, dict)
                and det_obj.get("available") is not False
                and (det_obj.get("detected") is True)
            )

        can_address_player = bool(has_los and is_detected)
        if not can_address_player:
            effective_mode = "self"
        else:
            effective_mode = "pass_by" if str(bark_mode or "pass_by").strip().lower() == "pass_by" else "self"

        # Gather 0-token local context
        pers_summary, pers_goals = get_or_create_personality(
            api_key, model_name, world_id, npc_id, display_name, entity_type
        )
        npc_mem = load_memory(world_id, npc_id)
        perm_memories = [
            str(entry).strip() for entry in (npc_mem.get("permanent_entries") or [])[-3:]
            if str(entry or "").strip()
        ]
        dm_snap = dm_director.load_dm_snapshot(world_id, npc_id=npc_id, active_cell=active_cell)
        dm_mood = str((dm_snap.get("dm_state") or {}).get("mood") or "").strip()
        top_npc_quest = None
        npc_base_low = npc_id_low.split("#", 1)[0].rstrip("0123456789")
        for q_item in (dm_snap.get("active_quests") or []):
            if not isinstance(q_item, dict):
                continue
            giver_low = str(q_item.get("giver_npc_id") or "").strip().lower()
            if giver_low and (
                giver_low == npc_id_low
                or (npc_base_low and giver_low.split("#", 1)[0].rstrip("0123456789") == npc_base_low)
            ):
                top_npc_quest = q_item
                break

        npc_disp = target_data.get("disposition")
        if npc_disp is None and isinstance(matched_ent, dict):
            npc_disp = matched_ent.get("disposition")
            if npc_disp is None:
                npc_disp = ent_stats.get("disposition")

        # Build lean, crisp system prompt for a single ambient bark
        is_creature_bark = (
            "creature" in str(entity_type or "").lower()
            or npc_race.lower() in ("creature", "ghost", "undead", "robot", "construct", "automaton", "daedra")
        )
        if is_creature_bark:
            creature_role_desc = {
                "ghost": "an ancestral spirit/ghost",
                "undead": "an undead creature",
                "robot": "an ancient Dwemer/Clockwork construct",
                "daedra": "a proud Daedra",
            }.get(npc_race.lower(), "a conscious creature/monster")
            ctx_lines = [
                f"You are {display_name}, {creature_role_desc} in {active_cell}, Vvardenfell (The Elder Scrolls III: Morrowind).",
                "Monster Voice: Speak pure, expressive words matching your creature's mind and territory (never *hiss*, *click*, or stage directions).",
            ]
        else:
            ctx_lines = [
                f"You are {display_name} ({npc_race} {npc_class}"
                + (f", {npc_faction}" if npc_faction and npc_faction.lower() not in ("none", "null") else "")
                + f") in {active_cell}, Vvardenfell (The Elder Scrolls III: Morrowind).",
            ]
        if weather or game_time:
            wt_parts = []
            if weather:
                wt_parts.append(f"Weather: {weather}")
            if game_time:
                wt_parts.append(f"Time: {game_time}")
            ctx_lines.append(" | ".join(wt_parts))
        if canon_entry.get("home_details"):
            ctx_lines.append(f"Background: {str(canon_entry['home_details'])[:220]}")
        elif pers_summary:
            ctx_lines.append(f"Demeanor: {str(pers_summary)[:220]}")
        if pers_goals:
            ctx_lines.append(f"Preoccupation: {str(pers_goals)[:160]}")
        if dm_mood and dm_mood.lower() not in ("grounded", "neutral", "immersive"):
            ctx_lines.append(f"Local Mood: {dm_mood}")

        p_name_check = str(player_data.get("name") or "").strip().lower()
        race_low = npc_race.lower()
        if "khajiit" in race_low:
            ctx_lines.append("Speech Style: Refer to yourself strictly in third person ('this one' or your name).")
        elif "argonian" in race_low:
            ctx_lines.append("Speech Style: Quiet, observant, soft sibilance.")

        mind = _npc_mind.mind()
        social_beat = None
        social_id = fieldcraft.name_key(instance_id or npc_id)
        if mind:
            _npc_mind.safe(mind.observe_social, social_id, display_name, active_cell, npc_mem.get("short_term") or ())
            if effective_mode == "pass_by" and not is_creature_bark and not target_data.get("hostile"):
                social_beat = _npc_mind.safe(mind.social_bark, social_id, active_cell, npc_disp, top_npc_quest)
        dm_cue = str(request_data.get("dm_cue") or "").strip()

        if effective_mode == "self":
            bark_witnesses, _bark_wmeta = get_recently_detected_speakers(
                world_id,
                [{"id": npc_id, "name": display_name, "instance_id": instance_id}],
                active_cell,
            )
            if dm_cue:
                ctx_lines.append(
                    f"DM Scene Cue: {dm_cue[:220]} "
                    "(Keep this strictly private to yourself—never mention or address any unseen listener.)"
                )
            if bark_witnesses:
                ctx_lines.append(
                    "MODE: PRIVATE SELF-MUTTER (EAVESDROP PRIVACY). You do NOT see the player right now, and you MUST NOT greet, address, or speak to anyone. "
                    "You remember someone passed through this area moments ago, so you may mutter quietly under your breath about keeping your guard up or your daily work."
                )
            else:
                ctx_lines.append(
                    "MODE: PRIVATE SELF-MUTTER (STRICT PRIVACY). You do NOT see or notice the player. "
                    "Mutter aloud ONLY to yourself about your work, tired legs, the weather, time of day, local rumors, or personal preoccupation. "
                    "NEVER mention, notice, greet, or refer to the player, any traveler, any 'outlander', or any 'newcomer'."
                )
            user_prompt = "Mutter one brief in-character line aloud to yourself."
        else:
            p_name = str(player_data.get("name") or "Traveler").strip()
            p_race = str(player_data.get("race") or "").strip()
            try:
                p_bounty = int(player_data.get("bounty") or 0)
            except (TypeError, ValueError):
                p_bounty = 0
            p_sneaking = player_data.get("is_sneaking") is True
            p_factions_raw = player_data.get("factions") or []
            p_fac_names = []
            if isinstance(p_factions_raw, list):
                for fac in p_factions_raw[:2]:
                    if isinstance(fac, dict):
                        fn = fac.get("name") or fac.get("id")
                        if fn:
                            p_fac_names.append(str(fn))
                    elif isinstance(fac, str) and fac.strip():
                        p_fac_names.append(fac.strip())

            traveler_bits = [p_name]
            if p_race:
                traveler_bits.append(p_race)
            if p_fac_names:
                traveler_bits.append(f"factions: {', '.join(p_fac_names)}")
            if npc_disp is not None:
                traveler_bits.append(f"your disposition: {npc_disp}/100")
            if p_bounty > 0:
                traveler_bits.append(f"ACTIVE BOUNTY: {p_bounty} septims")
            if p_sneaking:
                traveler_bits.append("crouching/sneaking suspiciously")
            if distance_to_player is not None:
                try:
                    traveler_bits.append(f"~{int(float(distance_to_player))} units away")
                except (TypeError, ValueError):
                    pass
            ctx_lines.append("Passing Traveler: " + ", ".join(traveler_bits))
            if top_npc_quest:
                q_t = str(top_npc_quest.get("title") or "").strip()
                q_d = str(top_npc_quest.get("description") or "").strip()
                if q_t:
                    ctx_lines.append(f"Active Quest You Gave Them: {q_t}" + (f" ({q_d[:100]})" if q_d else ""))
            if perm_memories:
                ctx_lines.append("Permanent Memories: " + " | ".join(m[:120] for m in perm_memories))
            if dm_cue:
                ctx_lines.append(f"DM Scene Cue: {dm_cue[:220]}")
            ctx_lines.append(
                "MODE: PASSING REMARK. Speak one brief, natural passing remark to or about the traveler walking by, "
                "grounded in your role (guard, trader, villager, etc.), disposition, and current moment. "
                "Keep it casual and complete in one short line."
            )
            user_prompt = "Speak one brief in-character passing remark as the traveler walks by."

        ctx_lines.append(
            "STRICT RULES: This is NOT a conversation. Emit ONLY ONE brief, emotionally vivid Third Era Vvardenfell spoken line (4-16 words max). "
            "Put genuine feeling into phrasing, natural contractions, and expressive punctuation ('!', '?', '...', commas) so it sounds alive, never flat. "
            "NO speaker name prefix, NO quotes, NO *stage directions*, NO (parentheticals), NO [TAGS], "
            "and NO multi-part questions inviting a full interview."
        )
        sys_prompt = "\n".join(ctx_lines)
        sys_prompt += f"\nYou are {display_name}. Never say your own name out loud."

        if interlude:
            try:
                plan = _world_bark_plan(world_id, display_name, raw_npc_id, target_data, request_data,
                                        True, active_cell, is_creature_bark, lines=3)
            except Exception as exc:
                _world.we.log_error("world self-interlude", exc)
                return json.dumps({"status": "error", "reason": "world_engine_failed"})
            sys_prompt = plan.system + (
                "\nFor this private aside write all three distinct replies in this one answer. "
                "Begin each reply with its number: 1), 2), 3). End every reply with punctuation."
            )
            user_prompt = plan.user + (
                "\nThis is an RPG character's private three-beat aside. Write three numbered replies, "
                "each one complete short sentence, all by the same NPC to themself. "
                "1) A concrete professional preference. 2) A different practical reason. "
                "3) Another distinct consideration, not an intention or promise. "
                "No greetings, filler, name labels, imagined listeners, stage directions, player references, "
                "invented current events, possessions, or future actions."
            )
            private_evidence = []
            if not is_creature_bark:
                private_evidence = _actor_public_evidence(_world.engine().adapter, raw_npc_id, display_name, limit=1)
                sys_prompt = (f"You are {display_name}, {npc_race}, recorded class {npc_class}, currently in {active_cell}. "
                              "Speak three short, distinct private opinions, no listener. A class describes general competencies, not a current duty. "
                              "Do not claim a past incident, present possession, private relationship, job order, future action, promise or unseen actor. "
                              "Use ordinary words in Morrowind's voice, not sermons or metaphors. Output exactly three numbered complete sentences, 1), 2), 3).")
                if private_evidence:
                    sys_prompt += "\n" + "\n".join(private_evidence)
                user_prompt = ("Give one personal preference, a different practical reason, then another distinct professional consideration. "
                               "Do not say what you intend to do, what you have done, or what anyone else has done.")
        elif not social_beat:  # the AI DM directs passing remarks; the world supplies the truth
            _bark_presence = "hidden" if effective_mode == "self" else "near"
            _bark_speaker = _world_bark_speaker(display_name, raw_npc_id, target_data, is_creature_bark)
            try:
                _w_bark_opts = _world.bark_options(world_id, _bark_speaker, request_data, _bark_presence, place=active_cell)
            except Exception as _w_err:
                _world.we.log_error("world bark options", _w_err)
                return json.dumps({"status": "error", "error": f"World Engine: {_w_err}", "reason": "world_engine_failed"})
            try:
                _dm_remark = dm_director.direct_remark(
                    world_id, {**_bark_speaker, "id": raw_npc_id, "class": npc_class, "faction": npc_faction},
                    _w_bark_opts,
                    llm_call=lambda dm_sys, dm_prompt: call_gemini_single_prompt(
                        api_key, model_name, dm_prompt, max_tokens=160, system_instruction=dm_sys,
                        response_mime_type="application/json", should_stop=background_should_wait),
                    active_cell=active_cell, weather=_world.we.scene_weather(weather, request_data.get("_scene_interior")), game_time=game_time, presence=_bark_presence,
                    dm_cue=dm_cue,
                    canon_lookup=lambda aid, aname: prompt_generator.get_canonical_npc_lore(str(aid or "").split("#", 1)[0], aname))
            except StreamStopped:
                return json.dumps({"status": "skipped", "reason": "player_busy"})
            if _dm_remark.get("error"):
                return json.dumps({"status": "error", "error": f"AI DM: {_dm_remark['error']}", "reason": "dm_director_failed"})
            try:
                _w_bark = _world_bark_plan(world_id, display_name, raw_npc_id, target_data, request_data,
                                           effective_mode == "self", active_cell, is_creature_bark,
                                           choice=_dm_remark["choice"], angle=_dm_remark["angle"])
            except Exception as _w_err:
                _world.we.log_error("world bark plan", _w_err)
                return json.dumps({"status": "error", "error": f"World Engine: {_w_err}", "reason": "world_engine_failed"})
            sys_prompt, user_prompt = _w_bark.system, _w_bark.user
        def _bark_should_stop():
            if force_immediate:
                with active_interactive_lock:
                    return active_interactive_count >= min_blocking_interactive
            return background_should_wait()

        if _bark_should_stop():
            return json.dumps({"status": "skipped", "reason": "player_busy"})

        local_interlude_rows = None
        bark_streamed = False
        if interlude and LLM_CONFIG.get("provider") == "local":
            local_interlude_rows = []
            local_beats = []
            bark_req_id = str(request_data.get("request_id") or f"bark_{int(time.time()*1000)}")
            voice_on = bool(sentient_voice.VOICE_CONFIG.get("tts_enabled",False)) and bool(request_data.get("voice_enabled",True))
            # OpenMW's ambient receiver consumes a final three-line packet. MWSE can deliver each
            # through its established sentence channel without waiting for the other replies.
            bark_streamed = (mw_ipc.capture_stream_sink() is not None and
                             getattr(_GROUNDING_SELECTION,"runtime","") == "mwse")
            schema = {"type":"object", "properties":{"say":{"type":"string"}},
                      "required":["say"], "additionalProperties":False}
            try:
                for index in range(1,4):
                    if _bark_should_stop():raise StreamStopped()
                    step_system, step = _local_interlude_request(plan, display_name, npc_race, npc_class,
                                                               active_cell, index, local_beats)
                    if private_evidence:
                        step_system += "\n" + "\n".join(private_evidence)[:580]
                    reason = ""
                    for attempt in range(2):
                        task=step + ("\nRejected: "+reason+". Give one different short private opinion." if reason else "")
                        raw=call_gemini_api(api_key,model_name,step_system,[{"role":"user","text":task}],
                            max_tokens=70, response_mime_type="application/json", response_schema=schema,
                            should_stop=_bark_should_stop,fallback_model=None,single_attempt=True,ide_dialogue=True)
                        if not raw:
                            return json.dumps({"status":"error","reason":"empty_interlude_reply","bark_streamed":bark_streamed})
                        try:
                            clean=_local_interlude_text(raw,local_beats)
                            checked=lore_check.validate(clean,display_name,world_id,request_data,active_cell)
                            if not checked or checked != clean:
                                raise ValueError("lore validation changed or rejected the line")
                            break
                        except ValueError as exc:
                            reason=str(exc)
                            if attempt:
                                print(f"[AI CORE BARK ERROR] {display_name}: invalid local beat {index}/3: {exc}")
                                return json.dumps({"status":"error","reason":"invalid_interlude_reply","bark_streamed":bark_streamed})
                    row={"text":clean}
                    if voice_on:
                        path=sentient_voice.generate_npc_speech(clean,race=npc_race,
                            gender="creature" if is_creature_bark else npc_gender,npc_name=display_name,
                            creature_key=raw_npc_id.split("#",1)[0] if is_creature_bark else None,
                            creature_type=npc_creature_type or None if is_creature_bark else None,
                            req_id=f"{bark_req_id}_reply_{index}")
                        duration=sentient_voice.get_audio_duration_seconds(path) if path else None
                        if not path or not duration or duration<=0:
                            return json.dumps({"status":"error","reason":"interlude_voice_failed","bark_streamed":bark_streamed})
                        row.update(audio_file=path,audio_duration=duration)
                    if _bark_should_stop():raise StreamStopped()
                    local_beats.append(clean);local_interlude_rows.append(row)
                    if bark_streamed:
                        mw_ipc.emit_stream_sentence(index-1,display_name,clean,row.get("audio_file"),
                            row.get("audio_duration"),speaker_id=npc_id,bark=True)
                reply="\n".join(local_beats)
                print(f"[INTERLUDE LOCAL] {display_name}: 3 separate model requests")
            except StreamStopped:
                return json.dumps({"status":"skipped","reason":"yielded_to_player"})
        else:
            try:
                reply = social_beat[1] if social_beat else call_gemini_api(
                    api_key,
                    model_name,
                    sys_prompt,
                    [{"role": "user", "text": user_prompt}],
                    max_tokens=340 if interlude else 64,
                    should_stop=_bark_should_stop,
                    single_attempt=interlude and LLM_CONFIG.get("provider") in ("openrouter", "gemini"),
                    fallback_model=None if interlude else LLM_CONFIG.get("fallback_model"),
                    ide_dialogue=interlude,
                )
            except StreamStopped:
                print(f"[AI CORE BARK] Yielded to player conversation ({display_name}).")
                return json.dumps({"status": "skipped", "reason": "yielded_to_player"})

        if interlude and local_interlude_rows is None and reply:
            for attempt in range(2):
                proposed, _format = _split_self_interlude_reply(clean_utf8_to_ansi(reply))
                reason = ("expected three numbered complete private replies" if len(proposed) != 3 else
                          next((r for line in proposed if (r := _private_bark_intent_rejection(line))), ""))
                if not reason:
                    break
                if attempt:
                    print(f"[AI CORE BARK ERROR] {display_name}: {reason}")
                    return json.dumps({"status":"error","reason":"invalid_interlude_reply"})
                try:
                    reply=call_gemini_api(api_key,model_name,sys_prompt,
                          [{"role":"user","text":user_prompt+"\nRejected: "+reason+". Regenerate all three as personal opinions only."}],
                          max_tokens=340,should_stop=_bark_should_stop,fallback_model=None,single_attempt=True,ide_dialogue=True)
                except StreamStopped:
                    return json.dumps({"status":"skipped","reason":"yielded_to_player"})
                if not reply:
                    return json.dumps({"status":"skipped","reason":"empty_reply"})
        reply = clean_utf8_to_ansi(reply)
        if not reply:
            return json.dumps({"status": "skipped", "reason": "empty_reply"})

        # Strip any stray engine action tags or bracketed tags (ambient barks NEVER execute actions)
        clean_text, _ = parse_engine_action_tags(reply)
        clean_text = re.sub(r'<(?:thought|think)>.*?</(?:thought|think)>', '', clean_text, flags=re.DOTALL | re.IGNORECASE)
        clean_text = re.sub(r'\[[^\]]*\]', '', clean_text)
        clean_text = re.sub(r'\*[^*]+\*', '', clean_text)
        clean_text = re.sub(r'\([^)]+\)', '', clean_text)

        if interlude:
            candidate_lines, reply_format = _split_self_interlude_reply(clean_text)
            if len(candidate_lines) != 3:
                print(f"[AI CORE BARK ERROR] {display_name}: expected 3 interlude replies, "
                      f"got {len(candidate_lines)} (format: {reply_format}).")
                return json.dumps({"status": "error", "reason": "invalid_interlude_count"})
            beats = []
            for line in candidate_lines:
                line = clean_dialogue_text(line, display_name, world_id)
                line = strip_memory_markdown(_drop_own_name(line, display_name)).strip().strip('"')
                line = lore_check.validate(line, display_name, world_id, request_data, active_cell) if line else ""
                if not line or len(line.split()) < 5 or line[-1] not in ".!?" or line.casefold() in {x.casefold() for x in beats}:
                    print(f"[AI CORE BARK ERROR] {display_name}: incomplete or duplicate interlude reply {len(beats) + 1}.")
                    return json.dumps({"status": "error", "reason": "invalid_interlude_reply"})
                beats.append(line)
            clean_text = " ".join(beats)
        else:
            clean_text = next((ln.strip() for ln in clean_text.splitlines() if ln.strip()), "")
            clean_text = clean_dialogue_text(clean_text, display_name, world_id)
            clean_text = _drop_own_name(clean_text, display_name)
            clean_text = strip_memory_markdown(clean_text)
            if clean_text:
                clean_text = lore_check.validate(clean_text, display_name, world_id, request_data, active_cell)
            clean_text = clean_text.strip().strip('"').strip()
            if len(clean_text) >= 2 and clean_text[0] == "'" and clean_text[-1] == "'":
                clean_text = clean_text[1:-1].strip()

            if clean_text:
                for m_end in re.finditer(r'[.!?]+(?:\s+|$)', clean_text):
                    if m_end.end() >= 8:
                        clean_text = clean_text[:m_end.end()].strip()
                        break
                if len(clean_text) > 160:
                    clipped = clean_text[:157].rsplit(" ", 1)[0].rstrip(" ,;:-")
                    clean_text = (clipped or clean_text[:157]).rstrip() + "..."

        if not clean_text:
            return json.dumps({"status": "skipped", "reason": "empty_reply"})

        with _ambient_bark_lock:
            _ambient_bark_last[cooldown_key] = time.monotonic()

        # Optional cloned voice synthesis
        audio_vfs = None
        audio_duration = None
        voice_is_enabled = bool(sentient_voice.VOICE_CONFIG.get("tts_enabled", False)) and bool(request_data.get("voice_enabled", True))
        interlude_lines = local_interlude_rows
        if interlude and local_interlude_rows is None:
            bark_req_id = str(request_data.get("request_id") or f"bark_{int(time.time() * 1000)}")

            def synthesize_interlude_reply(text, index):
                return sentient_voice.generate_npc_speech(
                    text,
                    race=npc_race,
                    gender=("creature" if is_creature_bark else npc_gender),
                    npc_name=display_name,
                    creature_key=(raw_npc_id.split("#", 1)[0] if is_creature_bark else None),
                    creature_type=(npc_creature_type or None) if is_creature_bark else None,
                    req_id=f"{bark_req_id}_reply_{index}",
                )

            try:
                interlude_lines = _render_self_interlude(
                    beats, voice_enabled=voice_is_enabled, should_stop=_bark_should_stop,
                    synthesize=synthesize_interlude_reply,
                    duration_seconds=sentient_voice.get_audio_duration_seconds,
                )
            except StreamStopped:
                return json.dumps({"status": "skipped", "reason": "yielded_to_player"})
            except Exception as exc:
                print(f"[AI CORE BARK ERROR] {display_name}: {exc}")
                return json.dumps({"status": "error", "reason": "interlude_voice_failed"})
        elif not interlude and voice_is_enabled:
            try:
                bark_req_id = str(request_data.get("request_id") or f"bark_{int(time.time() * 1000)}")
                audio_vfs = sentient_voice.generate_npc_speech(
                    clean_text,
                    race=npc_race,
                    gender=("creature" if is_creature_bark else npc_gender),
                    npc_name=display_name,
                    creature_key=(raw_npc_id.split("#", 1)[0] if is_creature_bark else None),
                    creature_type=(npc_creature_type or None) if is_creature_bark else None,
                    req_id=bark_req_id,
                )
                if audio_vfs:
                    dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
                    if dur and dur > 0:
                        audio_duration = dur
            except Exception as v_err:
                print(f"[AI VOICE WARNING] Ambient bark TTS failed for '{display_name}': {v_err}")

        if interlude and _bark_should_stop():
            return json.dumps({"status": "skipped", "reason": "yielded_to_player"})
        # Lightweight memory note (capped, deduplicated; no LLM compression or DM pulse)
        try:
            note_text = f"[Ambient remark in {active_cell}]: {clean_text}"
            st_list = npc_mem.setdefault("short_term", [])
            recent_texts = [
                (m.get("text", "") if isinstance(m, dict) else str(m)).strip()
                for m in st_list[-3:]
            ]
            if note_text not in recent_texts:
                st_list.append({"role": "model", "text": note_text})
                if len(st_list) > 30:
                    npc_mem["short_term"] = st_list[-30:]
                save_memory(world_id, npc_id, npc_mem)
        except Exception as mem_err:
            print(f"[AI CORE WARNING] Failed to save ambient bark memory note for '{npc_id}': {mem_err}")

        if social_beat:
            _npc_mind.safe(mind.delivered_bark, social_id, social_beat[0])
        print(f"[AI CORE BARK] ({effective_mode}) {display_name} in {active_cell}: {clean_text}")
        if interlude_lines is not None:
            for line in interlude_lines:
                console.feed(f"{display_name}: {line['text']}", "npc", log=False)
        else:
            console.feed(f"{display_name}: {clean_text}", "npc", log=False)

        res_dict = {
            "done": True,
            "status": "ok",
            "bark": True,
            "bark_mode": effective_mode,
            "self_interlude": interlude,
            "speaker": display_name,
            "speaker_id": npc_id,
            "display_name": display_name,
            "reply": clean_text,
            "subtitle": {"speaker": display_name, "text": clean_text},
        }
        if interlude_lines is not None:
            res_dict["bark_lines"] = interlude_lines
            res_dict["bark_streamed"] = bark_streamed
        else:
            if audio_vfs:
                res_dict["audio_file"] = audio_vfs
            if audio_duration:
                res_dict["audio_duration"] = audio_duration
        return json.dumps(res_dict, ensure_ascii=False)
    finally:
        _radiant_lock.release()

def _player_speak_listeners(nearby_entities, request_data):
    """Who can hear the player and may answer: the current conversation partner first, then nearest first.

    The player's line is written to the first of them, and the same list decides who answers, so the person
    spoken to is the person who replies.
    """
    nearby_candidates = []
    if nearby_entities and isinstance(nearby_entities, list):
        for ent in nearby_entities:
            if not isinstance(ent, dict):
                continue
            ent_type = _nearby_actor_type(ent)
            ent_id = str(ent.get("id") or ent.get("record_id") or "").strip()
            if not ent_id or ent_id.lower() == "player":
                continue
            # Must be an NPC or creature that can actually hear the player: within 1000 units
            # and in line of sight (or close enough to hear around a corner). 1500 units with
            # no sight check let people across the room "answer" (2026-11-30).
            if ent_type:
                dist = ent.get("distance", 9999)
                try:
                    dist = float(dist)
                except Exception:
                    dist = 9999.0
                los = ent.get("line_of_sight") if isinstance(ent.get("line_of_sight"), dict) else {}
                in_sight = los.get("visible") is not False
                if dist <= 1000 and (in_sight or dist <= 350):
                    c_name = ent.get("name") or ent_id
                    c_stats = ent.get("stats") if isinstance(ent.get("stats"), dict) else {}
                    c_race = ent.get("race") or c_stats.get("race") or ""
                    c_gender = ent.get("gender") or c_stats.get("gender") or "male"
                    c_class = ent.get("class") or c_stats.get("class") or ""
                    nearby_candidates.append({
                        "id": ent_id,
                        "raw_id": str(ent.get("raw_id") or ent.get("record_id") or ""),
                        "instance_id": str(ent.get("instance_id") or ""),
                        "name": c_name,
                        "distance": dist,
                        "race": c_race,
                        "gender": c_gender,
                        "class": c_class,
                        "age": ent.get("age") if ent.get("age") is not None else c_stats.get("age"),
                        "child": bool(ent.get("child") or ent.get("is_child") or c_stats.get("child")),
                        "minor": bool(ent.get("minor") or c_stats.get("minor")),
                        "entity_type": ent_type or "NPC",
                        "creature_type": str(ent.get("creature_type") or c_stats.get("creature_type") or ""),
                    })
    # CREATURE_SPEECH: creatures that may not talk never answer the player aloud.
    nearby_candidates = gameplay.filter_speaking_actors(nearby_candidates)

    # Core authority over who may answer the player aloud. Off by default; it is
    # enabled only by SENTIENT_SCENE_AUTHORITY=core. Every other path stays legacy.
    if read_scene_authority(os.environ, ".env") == "core":
        scene_context = request_data.get("_canonical_context")
        core_decision = scene_context.get("core_scene") if isinstance(scene_context, dict) else None
        nearby_candidates, gate_reason = gate_addressees(nearby_candidates, core_decision)
        print(f"[SENTIENT CORE AUTHORITY] player_speak: {gate_reason}")

    nearby_candidates.sort(key=lambda x: x["distance"])
    # The player's current conversation partner hears them first.
    partner_id = str(request_data.get("partner_id") or "").strip().lower()
    if partner_id:
        nearby_candidates.sort(key=lambda x: 0 if partner_id in {str(x.get("id") or "").lower(),
                                                                  str(x.get("instance_id") or "").lower()} else 1)
    return nearby_candidates


_VOICE_STATUS_SESSION = f"{os.getpid()}-{int(time.time())}"
_voice_status_seq = 0
_voice_status_lock = threading.Lock()


def _voice_status_path():
    return os.path.join(os.environ["SENTIENT_GAME_ROOT"], "Data Files", "scripts", "sentient_morrowind",
                        "voice_status.json")


def _publish_voice_status(state, message=""):
    """Tell the game what the NPC voices are doing (2026-12-05).

    Both games read Data Files/scripts/sentient_morrowind/voice_status.json about once a second (MWSE timer,
    OpenMW onUpdate) and show each new message once, so the player sees "NPC voices are loading", the time
    left, and "NPC voices are ready" instead of NPCs that stay silent for a minute with no reason given.
    """
    global _voice_status_seq
    with _voice_status_lock:
        _voice_status_seq += 1
        data = {"session": _VOICE_STATUS_SESSION, "seq": _voice_status_seq, "state": state, "message": message}
        path = _voice_status_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
        except Exception as exc:
            print(f"[AI CORE WARNING] Could not write voice_status.json: {exc}")


def _voice_wait_text(seconds_left):
    return (f"NPC voices are still loading. Please wait about {int(seconds_left)} seconds, then try again."
            if seconds_left and seconds_left > 5 else
            "NPC voices are still loading. Please wait a few seconds, then try again.")


def _voice_loading_response(seconds_left):
    """What a talk / mic / O request gets while the voice model loads: a clear notice, never a silent NPC line."""
    return {
        "done": True,
        "status": "voice_loading",
        "reply": "",
        "notice": _voice_wait_text(seconds_left),
        "retry_after": int(seconds_left or 5),
        "commands": [],
        "actions": [],
    }


def _announce_voice_ready(timeout_s=240.0):
    """Follow the freshly started voice server until it can speak (its model takes about a minute) and keep the
    console and the game told: loading, roughly how long is left, then ready (or why it failed)."""
    started = time.monotonic()
    _publish_voice_status("loading", "NPC voices are loading (about a minute). NPCs will talk as soon as their voices are ready.")
    last_update = started
    while time.monotonic() - started < timeout_s:
        try:
            with urlopen_local("http://127.0.0.1:8021/status", timeout=2) as response:
                state = json.loads(response.read() or b"{}").get("status")
        except Exception:
            state = ""
        if state == "ok":
            console.feed("Voices ready.", "quiet", log=False)
            _publish_voice_status("ok", "NPC voices are ready. NPCs can talk now.")
            return
        if state == "error":
            console.feed("The voice model failed to load. See tools\\voice-clone\\clone_server.log.", "quiet", log=False)
            _publish_voice_status("error", "NPC voices failed to load. See tools\\voice-clone\\clone_server.log.")
            return
        now = time.monotonic()
        if now - last_update >= 20.0:
            last_update = now
            left = sentient_voice.voice_loading_seconds_left()
            if left is None:
                continue  # ready between the two checks: the next pass reports it
            text = (f"NPC voices are still loading (about {left} more seconds). Please wait."
                    if left > 5 else "NPC voices are still loading, nearly done. Please wait.")
            _publish_voice_status("loading", text)
        time.sleep(2.0)
    console.feed("The voice model did not start. See tools\\voice-clone\\clone_server.log.", "quiet", log=False)
    _publish_voice_status("error", "NPC voices did not start. See tools\\voice-clone\\clone_server.log.")



def _pose_actor_flags(world_id):
    """{id: actor} from the live pose feed, which carries the game's own creature flag for every actor."""
    out = {}
    try:
        paths = []
        try:
            paths.append(os.path.join(os.path.dirname(get_world_dir(world_id)), ".live_pose.json"))
        except Exception as dir_err:
            print(f"[AI CORE ERROR] Creature flags: no world folder for {world_id}: {dir_err}")
        if "_LIVE_MAP_DATA" in globals():
            paths.append(os.path.join(str(globals()["_LIVE_MAP_DATA"]), "worlds", ".live_pose.json"))
        for pth in paths:
            if os.path.isfile(pth):
                with open(pth, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                for a in (data.get("actors") or []) if isinstance(data, dict) else []:
                    if isinstance(a, dict) and a.get("id"):
                        out[str(a["id"]).lower().replace("0x", "").lstrip("0") or "0"] = a
                break
    except Exception as pose_err:
        print(f"[AI CORE ERROR] Creature flags: could not read the pose feed: {pose_err}")
    return out


def _tag_pose_creatures(world_id, entities):
    """The plugin may send a skeever as a plain NPC; the pose feed knows it is a creature. Mark it so it gets a
    creature's personality and voice (creatures still talk), not a 'Nord citizen' one."""
    flags = _pose_actor_flags(world_id)
    if not flags:
        return
    for ent in entities or []:
        if not isinstance(ent, dict):
            continue
        for k in ("refId", "instance_id", "id", "formId"):
            key = str(ent.get(k) or "").lower().replace("0x", "").lstrip("0")
            a = flags.get(key) if key else None
            if a is not None:
                if a.get("creature"):
                    ent["type"] = "Creature"
                    ent["entityType"] = "creature"
                    if not ent.get("race"):
                        ent["race"] = str(ent.get("name") or "creature").split(" (")[0]
                break


def _drop_own_name(line, speaker):
    """'Keep your wits about you, Brenuin...' said BY Brenuin: drop the speaker's own name used as an address."""
    first = re.split(r"[\s(]", str(speaker or "").strip(), maxsplit=1)[0]
    if len(first) < 3 or not line:
        return line
    n = re.escape(first)
    out = re.sub(rf",\s*{n}\b\s*(?=[.!?…]|$)", "", line)
    out = re.sub(rf"^{n}\s*,\s*", "", out)
    out = re.sub(rf",\s*{n}\s*,", ",", out)
    if out != line:
        print(f"[AI CORE BARK] {speaker} said their own name to nobody; removed it: {line!r}")
    return out.strip() or line

_AUTO_TALK_ROLES = ("P", "A", "B", "P", "A", "B")


def _auto_talk_cast(candidates):
    cast = []
    seen = set()
    for npc in candidates:
        key = str(npc.get("id") or "").casefold().strip()
        if not key or key in seen or not str(npc.get("name") or "").strip():
            continue
        seen.add(key)
        cast.append(npc)
        if len(cast) == 2:
            break
    return cast


def _parse_auto_talk_six(raw):
    lines = [line.strip() for line in str(raw or "").splitlines() if line.strip()]
    if len(lines) != len(_AUTO_TALK_ROLES):
        raise ValueError(f"Auto Talk expected six lines, received {len(lines)}.")
    result = []
    for expected, line in zip(_AUTO_TALK_ROLES, lines):
        label, sep, spoken = line.partition(":")
        text = spoken.strip()
        if label.strip() != expected or not sep or not text or "[" in text or "]" in text:
            raise ValueError(f"Auto Talk required speaker {expected} on line {len(result)+1}.")
        result.append((expected, text))
    return result


def _parse_auto_talk_structured(raw):
    """Only exact six-key JSON can enter the existing spoken-line validator."""
    keys = ("P1", "A1", "B1", "P2", "A2", "B2")
    def unique(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate Auto Talk role key")
            out[key] = value
        return out
    try:
        data = json.loads(str(raw or ""), object_pairs_hook=unique)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid structured Auto Talk batch") from exc
    if not isinstance(data, dict) or set(data) != set(keys):
        raise ValueError("expected exactly six structured Auto Talk role keys")
    if any(not isinstance(data[k], str) or "\n" in data[k] or "\r" in data[k] for k in keys):
        raise ValueError("each Auto Talk role must contain a single spoken line")
    return _parse_auto_talk_six("\n".join(f"{role}: {data[key]}" for role, key in zip(_AUTO_TALK_ROLES, keys)))


def _auto_talk_role_card(role, actor):
    facts = [f"{role} = {actor['name']}"]
    for field in ("race", "class", "gender"):
        value = str(actor.get(field) or "").strip()
        if value and value.casefold() not in ("unknown", "none", "null"):
            facts.append(f"{field}: {value}")
    return "; ".join(facts)


def _validate_auto_talk_turn(raw, role, names, prior, recent):
    line = str(raw or "").strip()
    if "\n" in line or "\r" in line:
        raise ValueError("expected exactly one physical spoken line")
    label, sep, text = line.partition(":")
    if label.strip() != role or not sep or not text.strip() or "[" in text or "]" in text:
        raise ValueError(f"expected one {role}: spoken line")
    text = text.strip().strip('"')
    own = names[role]
    # Prevent the observed self-address and third-person self-reference defects.
    parts = re.findall(r"[A-Za-z][A-Za-z'-]+", own)
    aliases = {own}
    if len(parts) > 1:
        aliases.update(part for part in parts if len(part) >= 4 and part.casefold() not in
                       {"lord","lady","constable","steward","bishop","court","jester","guard","chef"})

    if any(re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", text, re.I) for a in aliases if len(a) >= 3):
        raise ValueError("speaker used their own name as an address or third-person subject")
    reason = _static_scene_rejection([{"text": text}], list(recent) + list(prior), 1)
    if reason:
        raise ValueError(reason)
    from difflib import SequenceMatcher
    for previous in prior:
        if text.casefold() == str(previous).casefold() or SequenceMatcher(None, text.casefold(), str(previous).casefold(), autojunk=False).ratio() > .76:
            raise ValueError("repeated earlier spoken line")
    return text


def _auto_training_access_unverified(dossier):
    """Base training flags are not live entitlement; identify explicit conditional access terms."""
    if "training" not in ((dossier.get("base_record") or {}).get("ai_base") or {}).get("recorded_services", []):
        return False
    for info in dossier.get("actor_authored_dialogue", []):
        text = str(info.get("response") or "")
        if "train" not in str(info.get("topic") or "").casefold():
            continue
        if not (info.get("conditions") or info.get("player_faction")):
            continue
        if re.search(r"\b(?:only (?:to|for)|normally I don.t offer|since you.re one of us|members? only)\b",text,re.I):
            return True
    return False


def _validate_cloud_auto_address_and_proposal(role, text, names, roles=None, restricted_training=()):
    """Auto Talk is autonomous roleplay speech, not a game transaction receipt.
    Questions, wishes, service requests, offers, advice and intentions are allowed.
    Do not present an unexecuted immediate inventory/quest transaction as completed.
    """
    if re.search(r"\b(?:I|we)\s+(?:just\s+|have just\s+)(?:paid|bought|sold|gave|handed|transferred|unlocked|completed|accepted|joined)\b", text, re.I):
        raise ValueError("Auto Talk claimed an immediate completed game transaction without a receipt")
    if role in restricted_training:
        promised = re.search(r"\bI\s+(?:do\s+|can\s+|will\s+|would\s+|could\s+)?(?:teach|train)\s+(?:you|scouting|scouts?|stealth|combat)|\bI\s+(?:can\s+|will\s+|do\s+)?(?:offer|provide)\s+(?:you\s+)?training\b", text, re.I)
        qualified = re.search(r"\b(?:if you (?:qualify|are eligible|are permitted|meet the requirements)|check (?:your |the )?eligibility|depends on eligibility|if you meet (?:the |our )?requirements)\b", text, re.I)
        if promised and not qualified:
            raise ValueError("speaker offered condition-gated training without verified eligibility; ask about requirements or offer general advice")
    return text


def _auto_talk_six(api_key, model_name, world_id, request, candidates, player, place, in_combat):
    # Use the same persistent actor identity as direct talk and Listen.
    npcs = _auto_talk_cast([_resolve_actor_dict(world_id, c) for c in candidates])
    if len(npcs) != 2:
        return json.dumps({"status":"skipped", "done":True, "notice":"Auto Talk needs two nearby NPCs."})
    names = {"P":player["name"], "A":npcs[0]["name"], "B":npcs[1]["name"]}
    by_role = dict(zip(("A", "B"), npcs))
    adapter = _world.engine().adapter
    records = list(_open_mic_group_evidence(adapter, npcs, place, ""))
    # Keep the real observation even when a static record is not indexed.
    cards = [_auto_talk_role_card("P", player)] + [_auto_talk_role_card(r, a) for r,a in by_role.items()]
    quoted, style, recent = [], [], []
    for role, npc in by_role.items():
        canon = prompt_generator.get_canonical_npc_lore(npc.get("raw_id") or npc["id"], npc["name"]) or {}
        cue = _optional_auto_talk_style(player["name"], "player_speak", "__AUTO_SPEAK__", npc, canon, in_combat)
        if cue:
            style.append(f"When P speaks to {role}: {cue.strip()}")
        memory = load_memory(world_id, npc["id"]).get("short_term") or []
        for turn in memory[-3:]:
            if not isinstance(turn, dict) or turn.get("role") not in ("user","model") or not isinstance(turn.get("text"),str):
                continue
            speech = " ".join(turn["text"].split())[:200]
            if speech:
                who = role if turn["role"] == "model" else "player/other speaker"
                quoted.append(f"{who} recently said (speech, not proof of events): {speech}")
                if turn["role"] == "model":
                    recent.append(speech)
                elif turn["role"] == "user":
                    authored = adapter.public_actor_topic_answer(npc.get("raw_id") or npc["id"], speech, active_cell=place)
                    if authored:
                        evidence = f"{npc['name']} - exact public authored topic {authored['topic']} ({authored['plugin']}, INFO {authored['info_id']}): {authored['text']}"
                        if evidence not in records:
                            records.insert(0, evidence)
    # A recording of what the player actually said is the best subject; never invent an assignment.
    act_log = load_action_log(world_id).get("short_term") or []
    player_words = [str(x)[:250] for x in act_log[-8:] if player["name"].casefold() in str(x).casefold() and
                    re.search(r"\b(?:spoke aloud|said|asked)\b", str(x), re.I)]
    if player_words:
        quoted.append("Observed recent player speech: " + player_words[-1])
    system = ("You write playable Morrowind dialogue, not a narrator. Use the observed place, real cast and recent speech. "
              "Each line is the named speaker's own first-person words directed to another present person. Never address "
              "yourself by name or speak of yourself in third person. Continue a concrete subject raised by the player "
              "if present; otherwise ask about the other character's recorded occupation or present place. "
              "Let P roleplay autonomously with personality and initiative. Characters may flirt, haggle, ask for services, "
              "express plans, desire, advice, disagreement, or offer a plausible opportunity consistent with their recorded roles. "
              "Speech can propose actions but does not execute purchases, tasks, or other game-state changes. "
              "Exact authored facts outrank recent spoken claims; if they conflict, correct the mistaken claim naturally and do not repeat it. "
              "Never invent completed transactions, established events, named outsiders, duties, existing quests, property or rewards as facts. "
              "When something is unknown, ask rather than assert it. Speak naturally, not in abstract riddles. "
              "Each turn is one short complete spoken thought, at most two short sentences. Never repeat an earlier line.")
    if in_combat:
        system += " They are in combat; use short urgent speech about the immediate situation."
    brief = f"Place: {place}\n" + "\n".join(cards + records + quoted + style)
    local_mode = LLM_CONFIG.get("provider") == "local"
    stream = local_mode and mw_ipc.capture_stream_sink() is not None
    lines, spoken = [], []

    def wire_actor_id(npc):
        if npc is None:
            return "player"
        entity = str(npc["id"])
        instance = str(npc.get("instance_id") or "").strip()
        # OpenMW emits native instance separately, MWSE already uses a fully qualified reference id.
        return f"{entity}#{instance}" if instance and "#" not in entity and instance.casefold()!=entity.casefold() else entity

    def deliver(role, text, idx):
        npc = by_role.get(role)
        row = {"speaker":names[role], "text":text,"speaker_id":wire_actor_id(npc),"is_player":npc is None}
        if sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request.get("voice_enabled", True):
            try:
                mw_ipc.emit_status({"phase":"voicing"})
                request_id = f"{request.get('request_id') or 'auto6'}_{idx}"
                if npc:
                    audio = sentient_voice.generate_npc_speech(text, npc_name=npc["name"],
                        race=npc["race"], gender=npc["gender"], req_id=request_id)
                else:
                    audio = sentient_voice.generate_player_speech(text, player["name"], player["race"], player["gender"], request_id)
                if audio:
                    row["audio_file"] = audio
                    length = sentient_voice.get_audio_duration_seconds(audio)
                    if length and length > 0:
                        row["audio_duration"] = length
            except Exception as exc:
                print(f"[AUTO TALK VOICE ERROR] line {idx+1}: {exc}")
        if stream:
            mw_ipc.emit_stream_sentence(idx,row["speaker"],row["text"],row.get("audio_file"),
                row.get("audio_duration"),speaker_id=row["speaker_id"])
        lines.append(row)
        console.feed(f"{row['speaker']}: {row['text']}", "player" if row["is_player"] else "npc", log=False)

    try:
        if local_mode:
            for idx,role in enumerate(_AUTO_TALK_ROLES):
                other = ("A","P","A","B","P","A")[idx]
                actor = by_role.get(role,player)
                listener = by_role.get(other,player)
                # The small local model should inhabit one speaker, never simulate the entire cast.
                self_card = _auto_talk_role_card(role,actor).split(" = ",1)[-1]
                listener_card = _auto_talk_role_card(other,listener).split(" = ",1)[-1]
                local_system = (f"You are {self_card}. You are speaking directly to {listener['name']}. "
                                "Answer as yourself, using I or we if needed. You are NOT the listener. "
                                "Output only the words you say: no speaker name, labels, quotes, stage directions or self-address. "
                                "One natural spoken sentence of 8-24 words. Respond specifically to the other speaker's last remark. "
                                "Do not invent established facts, personal memories, existing duties, quests, rewards, visitors or places. Advice, proposals and plausible intentions are natural speech. "
                                "Never repeat a question someone just asked you. Do not echo their words; answer them. "
                                "Use ordinary literal words, not poetry, metaphors, racial stereotypes or vague philosophy. "
                                "Never provoke combat or claim a relationship, title, duty, or event not present in the facts. "
                                "If information is unknown, ask a short practical question "
                                "or express an opinion instead of claiming it. Speak in Third Era Morrowind style.")
                if in_combat: local_system += " A fight is happening; speak urgently."
                if role == "P":
                    local_system += " Roleplay autonomously: ask for services, bargain, flirt, make proposals, express intentions or opinions as appropriate. Never claim an unexecuted game action already happened."
                context = "\n".join(quoted[-3:])
                public_records = "\n".join(records[:6])[:1200]
                if lines:
                    prior="\n".join(f"{r['speaker']} said: {r['text']}" for r in lines[-2:])
                else:
                    prior="Begin with a specific follow-up to the observed player's topic or ask about the other person's recorded role."
                step=(f"Location: {place}. Listener: {listener_card}.\nVerified public facts:\n" + public_records + "\n" + context +
                      "\nRecent spoken words:\n" + prior +
                      ("\nFinish the subject with a short answer, not a question." if idx==5 else "") +
                      f"\nYour next words as {actor['name']} to {listener['name']}:")
                started=time.perf_counter()
                retry_reason = ""
                for attempt in range(2):
                    prompt_step = step
                    if retry_reason:
                        prompt_step += "\nPrevious line was rejected: " + retry_reason + ". Answer with a new valid sentence."
                    raw=call_gemini_api(api_key,model_name,local_system,[{"role":"user","text":prompt_step}],
                        max_tokens=64,fallback_model=None,single_attempt=True,ide_dialogue=True)
                    try:
                        value=str(raw or "").strip()
                        prefix,sep,body=value.partition(":")
                        # Accept an optional exact current-speaker prefix; never rewrite another speaker.
                        if sep and prefix.strip().casefold() in (role.casefold(), names[role].casefold()):
                            value=body.strip()
                        elif sep and prefix.strip().casefold() in {r.casefold() for r in names} | {nm.casefold() for nm in names.values()}:
                            raise ValueError("local model selected the wrong speaker")
                        clean=_validate_auto_talk_turn(f"{role}: {value}",role,names,[x["text"] for x in lines],recent)
                        _validate_cloud_auto_address_and_proposal(role,clean,names,{k:a.get("class","") for k,a in by_role.items()})
                        text=clean_dialogue_text(clean_utf8_to_ansi(clean),names[role],world_id)
                        if not text:raise ValueError("empty playable line")
                        break
                    except ValueError as exc:
                        retry_reason=str(exc)
                        if attempt:raise
                        print(f"[AUTO TALK LOCAL] retry line {idx+1}: {retry_reason}")
                spoken.append(f"{role}: {text}")
                generated=time.perf_counter()
                deliver(role,text,idx)
                print(f"[AUTO TALK LOCAL] line {idx+1}/6: model {generated-started:.2f}s, delivered {time.perf_counter()-started:.2f}s")
        else:
            restricted_training = set()
            for role, actor in by_role.items():
                dossier = adapter.npc_dossier(actor.get("raw_id") or actor["id"], include_dialogue=True, include_placements=False)
                if _auto_training_access_unverified(dossier):
                    restricted_training.add(role)
                    brief += (f"\n{role}: recorded training capability has conditional access. Current player's eligibility is not verified. "
                              "This is a boundary, NOT the suggested scene subject. For a fresh autonomous scene, choose a practical personal preference instead: "
                              "ask how the NPC personally prepares, chooses a route, manages supplies, or handles an ordinary difficulty. "
                              f"{role} answers with what they personally prefer or would do, not what they will teach, train, demonstrate to or provide for the player. "
                              "If the player's observed request actually concerns training, clarify that access must be checked; "
                              "do not offer a lesson or promise training. General advice is permitted without granting access. "
                              "Do not assume membership or reveal the restricted condition itself.")
            cloud_system = system + (" For a new scene, choose one concrete question about the speakers' recorded skills, "
                "personal preferences, hospitality, plans, or a hypothetical situation. Do not turn occupational labels "
                "into shared duties, verified patrol schedules, danger reports, route rankings, current locations of outsiders, "
                "or present stock, prices, and services unless the supplied evidence establishes them. A scout can discuss "
                "how they personally prepare; a rogue can disagree with a preference; a merchant can ask what the stranger needs. "
                "Ask, compare, or offer to check unknown things. Follow the positive role beats in the request. "
                "Labels stand outside speech; use I for yourself and you for the person you address. Do not speak your own "
                "name, title or character label inside your line. Do not copy authored text or previous turns verbatim.")
            batch=brief + ("\nSix beats: P asks one present person a specific practical or personal question; A answers "
                "from A's own verified role or preference; B adds a different view rather than borrowing A's role; "
                "P follows up on what was actually said; A offers a conditional next step or gives a reason; "
                "B closes with a distinct observation, opinion or future intention. If no current fact is known, "
                "give a useful conditional or subjective answer, never a fabricated fact. "
                "Return exactly six physical lines, labels in order P:, A:, B:, P:, A:, B:. No other content.")
            model_id = str(LLM_CONFIG.get("openrouter_model") or model_name or "")
            structured = LLM_CONFIG.get("provider") == "openrouter" and model_id == "nvidia/nemotron-3.5-super-vl:free"
            schema_kwargs = {}
            if structured:
                keys = ("P1", "A1", "B1", "P2", "A2", "B2")
                schema = {"type": "object", "properties": {k: {"type": "string"} for k in keys},
                          "required": list(keys), "additionalProperties": False}
                batch = batch.replace("Return exactly six physical lines, labels in order P:, A:, B:, P:, A:, B:. No other content.",
                                      "Return only a JSON object with keys P1, A1, B1, P2, A2, B2. Each value is only the spoken words, without a label.")
                schema_kwargs = {"response_mime_type": "application/json", "response_schema": schema}
            retry_reason=""
            for attempt in range(2):
                request_text=batch
                if retry_reason:
                    request_text += "\nThe last batch was rejected: "+retry_reason+". Regenerate all six lines from the original facts, not the rejected text."
                    if restricted_training and retry_reason.startswith("speaker offered condition-gated training"):
                        # Existing two-attempt budget; this is not a new attempt or a relaxed validation rule.
                        request_text += ("\nFor this correction, leave the training service entirely out of the scene. "
                            "P asks a concrete question about personal practice or a hypothetical journey; "
                            "A explains what A personally does or prefers; B gives B's own contrasting view. "
                            "P follows up on that practice, A explains why, and B gives a practical alternative. "
                            "No invitations to lessons, promises to teach, or offers of training. Keep all six turns and the exact original cast.")
                raw=call_gemini_api(api_key,model_name,cloud_system,[{"role":"user","text":request_text}],
                    max_tokens=600,fallback_model=None,single_attempt=True,ide_dialogue=True,**schema_kwargs)
                if not raw:
                    raise ValueError("cloud returned no batch")
                try:
                    script=(_parse_auto_talk_structured(raw) if structured else _parse_auto_talk_six(raw))
                    validated=[]
                    for role,value in script:
                        clean=_validate_auto_talk_turn(f"{role}: {value}",role,names,[x[1] for x in validated],recent)
                        _validate_cloud_auto_address_and_proposal(role,clean,names,{k:a.get("class","") for k,a in by_role.items()},restricted_training)
                        text=clean_dialogue_text(clean_utf8_to_ansi(clean),names[role],world_id)
                        if not text:raise ValueError("empty playable line")
                        validated.append((role,text))
                    break
                except ValueError as exc:
                    retry_reason=str(exc)
                    if attempt:raise
                    print(f"[AUTO TALK] same-model batch retry: {retry_reason}")
            for idx,(role,text) in enumerate(validated):
                deliver(role,text,idx)
    except ValueError as exc:
        print(f"[AUTO TALK ERROR] {exc}")
        return json.dumps({"status":"error","done":True,"notice":f"Auto Talk stopped after {len(lines)} valid lines: {exc}",
                           "auto_talk_streamed":stream,"auto_talk_lines":lines})
    print(f"[AUTO TALK] {len(lines)} validated turns, {'one local request per line' if local_mode else 'one cloud batch'}, cast={list(names.values())}")
    return json.dumps({"status":"ok","done":True,"mode":"player_speak","auto_talk_lines":lines,
                       "auto_talk_streamed":stream,"auto_talk_partner_id":wire_actor_id(npcs[0])},ensure_ascii=False)


def handle_player_speak(api_key, model_name, world_id, request_data, custom_sys_prompt=""):
    print("[AI PLAYER SPEAK] Generating spoken out loud character dialogue...")
    p_data = request_data.get("player_data") or {}
    if not p_data or not isinstance(p_data, dict):
        world_dir = get_world_dir(world_id)
        env_p = os.path.join(world_dir, "environment.json")
        if os.path.exists(env_p):
            try:
                with open(env_p, 'r', encoding='utf-8') as f:
                    p_data = json.load(f).get("player", {})
            except Exception:
                pass

    p_name = p_data.get("name", "Traveler")
    p_race = _race_or_missing(p_data.get("race"), "p_data line4401")
    p_gender = _field_or_missing(p_data.get("gender"), "gender", "p_data line4412")
    active_cell = request_data.get("active_cell") or p_data.get("cell", "Vvardenfell")
    nearby_entities = request_data.get("nearby_entities") or []
    _tag_pose_creatures(world_id, nearby_entities)
    _fight_on = bool(request_data.get("in_combat") or (p_data.get("in_combat") if isinstance(p_data, dict) else False)
                     or any(isinstance(e, dict) and (e.get("in_combat") or e.get("inCombat")) for e in nearby_entities))
    if not _fight_on:
        try:
            _recent = [str(a) for a in (load_action_log(world_id).get("short_term") or [])[-4:]]
            _fight_on = any("entered combat" in a for a in _recent) and not any("left combat" in a or "won the fight" in a for a in _recent)
        except Exception as fight_err:
            print(f"[AI CORE ERROR] Fight check: could not read recent events: {fight_err}")
    _fight_line = ("A FIGHT IS HAPPENING RIGHT NOW. Whoever answers is in it or watching it: a short, urgent reply "
                   "about the fight, in their own nature.\n\n") if _fight_on else ""
    # Pick who hears the line before writing it, so it is said to them; step 5 lets the same person answer.
    nearby_candidates = _player_speak_listeners(nearby_entities, request_data)
    listener = nearby_candidates[0] if nearby_candidates else None

    user_prompt = (request_data.get("prompt") or "").strip()
    if user_prompt == "__AUTO_SPEAK__" and request_data.get("auto_talk_turns") == 6:
        return _auto_talk_six(api_key, model_name, world_id, request_data, nearby_candidates,
                              {"name":p_name, "race":p_race, "gender":p_gender}, active_cell, _fight_on)
    is_custom_input = bool(
        user_prompt 
        and user_prompt != "__AUTO_SPEAK__" 
        and not user_prompt.startswith("__")
        and not user_prompt.lower().startswith("speak ")
        and not user_prompt.lower().startswith("reflect on")
        and not user_prompt.lower().startswith("ask ")
    )

    cloud_pair_reply = None
    player_streamed = False
    if is_custom_input:
        speech_text = user_prompt
    else:
        safe_name = re.sub(r'[^a-zA-Z0-9_]', '_', p_name)
        player_id = f"player_{safe_name}"
        player_mem = load_memory(world_id, player_id)
        action_log = load_action_log(world_id)
        quest_log = load_quest_log(world_id)

        # Retrieve or seed player's personality and long-term goals
        player_pers_summary = ""
        player_pers_goals = ""
        db = open_db(world_id)
        if db:
            cursor = db.cursor()
            try:
                cursor.execute("SELECT personality_summary, long_term_goals FROM character_personality WHERE world_id = ? AND npc_id = ? AND initialized = 1;", (world_id, player_id))
                row = cursor.fetchone()
                if row and row[0]:
                    player_pers_summary = row[0]
                    player_pers_goals = row[1] or ""
                else:
                    p_class = p_data.get("class", "Adventurer")
                    player_pers_summary = f"{p_name} is an observant, inquisitive {p_race} {p_class} traveling across Vvardenfell, seeking to explore, understand local cultures, and connect with people."
                    player_pers_goals = f"Survive and thrive on Vvardenfell, explore mysterious ruins, build rapport with honest locals, and master the {p_class} path."
                    cursor.execute("""INSERT OR REPLACE INTO character_personality 
                                     (world_id, npc_id, personality_summary, long_term_goals, initialized) 
                                     VALUES (?, ?, ?, ?, 1)""", 
                                   (world_id, player_id, player_pers_summary, player_pers_goals))
                    db.commit()
            except Exception as e:
                print(f"[AI CORE ERROR] Failed to query/seed player personality: {e}")
            db.close()

        p_data["personality_summary"] = player_pers_summary
        p_data["long_term_goals"] = player_pers_goals

        # Build enriched nearby descriptions with mutual memory / recent interactions
        nearby_descriptions = []
        listener_history = ""
        if nearby_entities and isinstance(nearby_entities, list):
            for ent in nearby_entities:
                if not isinstance(ent, dict):
                    continue
                ent_name = ent.get("name") or ent.get("id") or ""
                ent_id = str(ent.get("id") or "").strip()
                if not ent_name or ent_name.lower() in [p_name.lower(), "player"]:
                    continue
                dist = ent.get("distance", 999)
                try:
                    dist = int(float(dist))
                except Exception:
                    dist = 999
                
                interact_notes = []
                if ent_id:
                    ent_mem = load_memory(world_id, ent_id)
                    st_entries = ent_mem.get("short_term", [])[-2:]
                    for entry in st_entries:
                        txt = entry.get("text", "") if isinstance(entry, dict) else str(entry)
                        if txt:
                            txt_clean = re.sub(r'\s+', ' ', txt).strip()
                            if len(txt_clean) > 80:
                                txt_clean = txt_clean[:77] + "..."
                            interact_notes.append(txt_clean)
                
                # Check recent cell actions for this NPC
                for act in action_log.get("short_term", [])[-4:]:
                    if ent_name.lower() in act.lower():
                        clean_act = act.strip()
                        if len(clean_act) > 80:
                            clean_act = clean_act[:77] + "..."
                        if clean_act not in interact_notes:
                            interact_notes.append(clean_act)

                extra_rel = f" (Recent interaction: {'; '.join(interact_notes[:2])})" if interact_notes else ""
                nearby_descriptions.append(f"- {ent_name} (~{dist} units away){extra_rel}")
                if listener and ent_id and ent_id.lower() == str(listener["id"]).lower():
                    listener_history = "; ".join(interact_notes[:2])

        if _fight_on:
            nearby_descriptions.insert(0, "- A FIGHT IS HAPPENING RIGHT NOW. Speak like someone in the middle of it: short, urgent, about the fight.")
        cell_context = {
            "active_cell": active_cell,
            "nearby_entities": nearby_entities,
            "nearby_descriptions": nearby_descriptions,
            # The person the line is said to (None when nobody can hear the player).
            "addressee": dict(listener, history=listener_history) if listener else None,
        }

        prompt = prompt_generator.build_player_spoken_prompt(p_data, player_mem, cell_context, action_log, quest_log)
        if listener and user_prompt == "__AUTO_SPEAK__":
            listener_canon = prompt_generator.get_canonical_npc_lore(listener["id"], listener["name"]) or {}
            prompt += _optional_auto_talk_style(
                p_name, request_data.get("mode") or request_data.get("command"), user_prompt,
                listener, listener_canon, _fight_on,
            )
        prompt_generator.write_prompt_logic_info(world_id, "Player Spoken Dialogue", player_mem.get("short_term", []), prompt)

        # The memory transcript may end with the model's previous line.  Add a
        # fresh user turn so local OpenAI-compatible servers know this is a new
        # generation request rather than an incomplete transcript.
        player_history = list(player_mem.get("short_term", [])[-12:])  # older lines live in the journal
        to_whom = f" to {listener['name']}" if listener else ""
        player_history.append({
            "role": "user",
            "text": f"Generate the next short line you say aloud{to_whom} now. Output only what the player says aloud.",
        })
        if listener and LLM_CONFIG.get("provider") in ("gemini","openrouter"):
            # One cloud batch for both generated spoken turns; normal typed speech has only an NPC reply.
            pair_names={"P":p_name,"A":listener["name"]}
            pair_system=prompt + ("\nFor this request ONLY, write an exchange of two physical lines. "
                "The first is the player's own words, the second is a response from the specified NPC in their own voice. "
                "Do not invent facts, incidents, assignments, ownership, rewards, or speak of yourself by name. "
                "No narrator or explanations. Return exactly P: ... then A: ...")
            pair_history=player_history[:-1]+[{"role":"user","text":(
                f"Player {p_name} addresses {_auto_talk_role_card('A',listener)} at {active_cell}. "
                f"Recent interaction: {listener_history or '(none recorded)'}. Return P: followed by A: in one batch.")}]
            pair=call_gemini_api(api_key,model_name,pair_system,pair_history,max_tokens=220,
                fallback_model=None,single_attempt=True,ide_dialogue=True)
            try:
                parts=[x for x in str(pair or "").splitlines() if x.strip()]
                if len(parts)!=2:raise ValueError("cloud player/NPC exchange needs two lines")
                reply=_validate_auto_talk_turn(parts[0],"P",pair_names,[],[])
                nr=_validate_auto_talk_turn(parts[1],"A",pair_names,[reply],[])
                cloud_pair_reply=f"RESPONDING_NPC: {listener['name']}\\nREPLY: {nr}"
                # The eval parser expects a real newline.
                cloud_pair_reply=cloud_pair_reply.replace("\\n","\n")
            except ValueError as exc:
                print(f"[PLAYER SPEAK CLOUD ERROR] {exc}")
                return json.dumps({"done":True,"status":"error","notice":"Cloud dialogue returned an invalid two-line exchange."})
        else:
            reply = call_gemini_api(api_key, model_name, prompt, player_history, max_tokens=100,
                                    single_attempt=True,ide_dialogue=True)
        reply = clean_utf8_to_ansi(reply)
        if not reply:
            reply = "Have you got a moment?" if listener else "Quite a strange day here in Vvardenfell..."
        else:
            reply = clean_player_speech_text(reply)
            reply = strip_memory_markdown(reply)
            reply = reply.strip('"\'')
        _leak = re.match(r'^\s*(?:I\s+(?:said|say)\s+(?:aloud|out\s+loud)|said\s+aloud)\s*:\s*', reply, flags=re.IGNORECASE)
        if _leak:
            print(f"[AI PLAYER SPEAK] Model copied a memory prefix into the line; removed it: {reply[:80]!r}")
            reply = reply[_leak.end():].strip().strip('"\'')
        speech_text = reply

    # 1. Synthesize 3D audio in the player's voice
    audio_vfs = None
    try:
        if sentient_voice.VOICE_CONFIG.get("enabled", False) and speech_text:
            audio_vfs = sentient_voice.generate_player_speech(speech_text, p_name, p_race, p_gender, request_data.get("request_id", ""))
    except Exception as v_err:
        print(f"[AI VOICE WARNING] Player spoken voice synthesis failed: {v_err}")

    if (LLM_CONFIG.get("provider") == "local" and not is_custom_input and speech_text
            and mw_ipc.capture_stream_sink() is not None):
        p_dur = sentient_voice.get_audio_duration_seconds(audio_vfs) if audio_vfs else None
        mw_ipc.emit_stream_sentence(0,p_name,speech_text,audio_vfs,p_dur,speaker_id="player")
        player_streamed = True

    # 2. Distribute overheard dialogue to ALL nearby NPCs' memories!
    distribute_proximity_overhearing(
        world_id=world_id,
        nearby_entities=nearby_entities,
        exclude_ids=["player"],
        dialogue_entry_text=f"[Overheard {p_name} say aloud in {active_cell}]: \"{speech_text}\"",
        max_dist=1200.0,
        event_desc=f"{p_name} speaking aloud in {active_cell}"
    )

    # 3. Record in global action log
    try:
        action_log = load_action_log(world_id)
        action_log["short_term"].append(f"{p_name} spoke aloud in {active_cell}: \"{speech_text}\"")
        save_action_log(world_id, action_log)
    except Exception as e_act:
        print(f"[AI CORE ERROR] Failed to log spoken action event: {e_act}")

    # 4. Save to player's memory
    save_player_dialogue_memory(world_id, p_name, "model", speech_text,
                                api_key=api_key, model_name=model_name)

    # 5. Dynamic nearby NPC reaction evaluation (Hub / Area mode). nearby_candidates was picked before the line
    # was written (_player_speak_listeners), so the person the player spoke to answers first.
    if nearby_candidates:
        eval_candidates = nearby_candidates[:4]

        cand_profiles = []
        for c in ([] if cloud_pair_reply is not None else eval_candidates):
            c_summary, c_goals = get_or_create_personality(api_key, model_name, world_id, c["id"], c["name"], "NPC")
            c_mem = load_memory(world_id, c["id"])
            c_recent = []
            for m in c_mem.get("short_term", [])[-3:]:
                txt = m.get("text", "") if isinstance(m, dict) else str(m)
                if txt:
                    clean_m = re.sub(r'\s+', ' ', txt).strip()
                    if len(clean_m) > 90:
                        clean_m = clean_m[:87] + "..."
                    c_recent.append(clean_m)
            
            # Check recent action log for this candidate
            for act in action_log.get("short_term", [])[-4:]:
                if c["name"].lower() in act.lower():
                    clean_act = act.strip()
                    if len(clean_act) > 90:
                        clean_act = clean_act[:87] + "..."
                    if clean_act not in c_recent:
                        c_recent.append(clean_act)

            recent_str = "; ".join(c_recent[:2]) if c_recent else "No recent interactions."
            profile_lines = (
                f"- Name: {c['name']} (Race: {c['race'] or 'Dunmer'}, Class: {c['class'] or 'Citizen'}, Distance: {int(c['distance'])} units)\n"
                f"  * Personality & Mindset: {c_summary or 'A local resident living their life.'}\n"
                f"  * Motivations & Goals: {c_goals or 'Carry out their craft and prosper.'}\n"
                f"  * Shared History with {p_name}: {recent_str}"
            )
            cand_profiles.append(profile_lines)

        candidates_str = "\n".join(cand_profiles)

        eval_prompt = (
            f"You are the Morrowind NPC Reaction System in The Elder Scrolls III: Morrowind.\n"
            f"Location: {active_cell}\n"
            f"The player '{p_name}' ({p_race}) just spoke aloud{' in the middle of a fight' if _fight_on else ' in a relaxed, conversational manner'}:\n"
            f"\"{speech_text}\"\n\n"
            f"{_fight_line}"
            f"The following characters are nearby within earshot, each with their own personality, goals, and history with {p_name}:\n"
            f"{candidates_str}\n\n"
            f"Instructions:\n"
            f"- Determine if ANY of these nearby characters would react, chime in, answer, or acknowledge what {p_name} said aloud.\n"
            f"- CRITICAL PERSPECTIVE RULE: You are generating the dialogue of the RESPONDING NPC speaking TO the player '{p_name}'. The responding character is an established local resident speaking from THEIR own persona, trade, and life. They MUST NOT speak as '{p_name}', must NOT call themselves '{p_name}', must NOT act like a visiting explorer, and must speak directly to '{p_name}'!\n"
            f"- LIVING, RELAXED & EVOLVING CHARACTERS: Characters are living, breathing beings allowed to relax, live, and respond naturally. If a character was treated kindly, given gold/gifts, bartered with, or spoken to respectfully by {p_name}, they MUST respond with warmth, hospitality, friendship, or welcoming camaraderie rather than hostility or paranoid suspicion!\n"
            f"- HUMAN LIMITS & CONVERSATIONAL CURIOSITY: Characters have personal agency and realistic limits. If they've already received plenty of coin or repeated gifts, they politely acknowledge it, suggest relaxing, or steer the conversation to their craft, local gossip, or the history of their establishment.\n"
            f"- GOALS & OCCUPATION: Incorporate their personal goals, trades, or crafts naturally into their responses (e.g. an artisan mentioning their work, a merchant offering friendly advice, a citizen enjoying a moment of rest).\n"
            f"- Only actively hostile enemies, aggressive creatures, or hardened criminals should give cold or aggressive rebukes.\n"
            f"- Tone and lore must follow authentic Third Era Vvardenfell.\n"
            f"- Keep the dialogue concise (1-2 spoken sentences max).\n"
            f"- If nobody would realistically respond (e.g. all nearby NPCs are completely preoccupied or distant), output strictly: NONE\n"
            f"- If one character replies, output strictly in this format:\n"
            f"RESPONDING_NPC: <Exact Name of the NPC>\n"
            f"REPLY: <Their spoken dialogue>\n"
        )

        try:
            eval_reply = cloud_pair_reply if cloud_pair_reply is not None else call_gemini_api(
                api_key,
                model_name,
                eval_prompt,
                [{
                    "role": "user",
                    "text": "Evaluate the nearby reaction now. Return NONE or the exact RESPONDING_NPC/REPLY format requested above.",
                }],
                max_tokens=100, single_attempt=True, ide_dialogue=True,
            )
            eval_reply = clean_utf8_to_ansi(eval_reply or "").strip()

            # Do not leave the player talking into silence if a local model
            # returns an empty message.  The candidate list has already passed
            # distance/visibility and creature-speech filters, so the nearest
            # eligible NPC is a safe conversational fallback.  A model response
            # of NONE is still respected.
            if not eval_reply:
                fallback = eval_candidates[0]
                eval_reply = (
                    f"RESPONDING_NPC: {fallback['name']}\n"
                    f"REPLY: {p_name}, I heard you. What brings you here?"
                )
                print(
                    f"[AI CORE WARNING] Player-speak reaction model returned empty; "
                    f"using nearby NPC fallback '{fallback['name']}'."
                )
            
            resp_npc_match = re.search(r'RESPONDING_NPC\s*:\s*(.+)', eval_reply, re.IGNORECASE)
            reply_match = re.search(r'REPLY\s*:\s*(.+)', eval_reply, re.IGNORECASE | re.DOTALL)
            
            if resp_npc_match and reply_match:
                cand_name = resp_npc_match.group(1).strip()
                npc_text = reply_match.group(1).strip()
                npc_text = clean_dialogue_text(npc_text, cand_name, world_id)
                npc_text = strip_memory_markdown(npc_text)
                npc_text = npc_text.strip('"\'')
                
                matched_cand = None
                for c in eval_candidates:
                    if (c["name"].lower() in cand_name.lower() or 
                        cand_name.lower() in c["name"].lower() or 
                        c["id"].lower() == cand_name.lower()):
                        matched_cand = c
                        break
                
                if matched_cand and npc_text:
                    # Save reply to the responding NPC's memory
                    try:
                        c_mem = load_memory(world_id, matched_cand["id"])
                        c_mem["short_term"].append({"role": "user", "text": f"{p_name} said aloud: \"{speech_text}\""})
                        c_mem["short_term"].append({"role": "model", "text": npc_text})
                        handle_compression(api_key, model_name, world_id, matched_cand["id"], c_mem, False)
                        save_memory(world_id, matched_cand["id"], c_mem)
                    except Exception as e_mem:
                        print(f"[AI CORE ERROR] Failed to save NPC spoken reply to memory: {e_mem}")

                    # Distribute NPC response to all other nearby bystanders within earshot
                    distribute_proximity_overhearing(
                        world_id=world_id,
                        nearby_entities=nearby_entities,
                        exclude_ids=["player", matched_cand["id"], matched_cand["name"]],
                        dialogue_entry_text=f"[Overheard {matched_cand['name']} reply to {p_name} in {active_cell}]: \"{npc_text}\"",
                        max_dist=1200.0,
                        event_desc=f"{matched_cand['name']} replying to {p_name} in {active_cell}"
                    )

                    # Update player's memory with the NPC's reply
                    save_player_dialogue_memory(world_id, p_name, "user", f"{matched_cand['name']} replied to me: \"{npc_text}\"",
                                                api_key=api_key, model_name=model_name)

                    # Save to global action log
                    try:
                        action_log = load_action_log(world_id)
                        action_log["short_term"].append(f"{matched_cand['name']} replied aloud to {p_name}: \"{npc_text}\"")
                        save_action_log(world_id, action_log)
                    except Exception as e_act:
                        print(f"[AI CORE ERROR] Failed to log NPC spoken reply event: {e_act}")

                    # Generate NPC voice
                    npc_audio_vfs = None
                    try:
                        if sentient_voice.VOICE_CONFIG.get("enabled", False) and npc_text:
                            req_id_npc = f"{request_data.get('request_id', '')}_npc"
                            cand_is_creature = (
                                "creature" in str(matched_cand.get("type") or "").lower()
                                or str(matched_cand.get("gender") or "").lower() == "creature"
                            )
                            npc_audio_vfs = sentient_voice.generate_npc_speech(
                                text=npc_text,
                                npc_name=matched_cand["name"],
                                race=matched_cand["race"],
                                gender=matched_cand["gender"],
                                creature_key=(str(matched_cand.get("id") or "").split("#", 1)[0] if cand_is_creature else None),
                                creature_type=(matched_cand.get("creature_type") or None) if cand_is_creature else None,
                                req_id=req_id_npc
                            )
                    except Exception as v_err:
                        print(f"[AI VOICE WARNING] Responding NPC voice synthesis failed: {v_err}")

                    print(f"[AI CORE SPOKEN] '{matched_cand['name']}' responded aloud to '{p_name}': \"{npc_text}\"")
                    console.feed(f"{p_name}: {speech_text}", "player", log=False)
                    console.feed(f"{matched_cand['name']}: {npc_text}", "npc", log=False)
                    res_dict = {
                        "done": True,
                        "player_text": speech_text,
                        "player_streamed": player_streamed,
                        "player_audio_file": audio_vfs,
                        "reply": npc_text,
                        "display_name": matched_cand["name"],
                        "speaker_id": matched_cand["id"],
                        "audio_file": npc_audio_vfs,
                        "subtitle": {"speaker": matched_cand["name"], "text": npc_text},
                        "mode": "player_speak"
                    }
                    if audio_vfs:
                        p_dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
                        if p_dur and p_dur > 0:
                            res_dict["player_audio_duration"] = p_dur
                    if npc_audio_vfs:
                        npc_dur = sentient_voice.get_audio_duration_seconds(npc_audio_vfs)
                        if npc_dur and npc_dur > 0:
                            res_dict["audio_duration"] = npc_dur
                    return json.dumps(res_dict)
        except Exception as e_eval:
            print(f"[AI CORE ERROR] Dynamic NPC speech reaction evaluation failed: {e_eval}")

    console.feed(f"{p_name}: {speech_text}", "player")
    res_dict = {
        "done": True,
        "reply": speech_text,
        "player_streamed": player_streamed,
        "display_name": p_name,
        "player_audio_file": audio_vfs,
        "subtitle": {"speaker": p_name, "text": speech_text},
        "mode": "player_speak"
    }
    if audio_vfs:
        res_dict["audio_file"] = audio_vfs
        p_dur = sentient_voice.get_audio_duration_seconds(audio_vfs)
        if p_dur and p_dur > 0:
            res_dict["player_audio_duration"] = p_dur
    return json.dumps(res_dict)

def resolve_item_name(world_id, item_id):
    if not item_id:
        return ""
    if str(item_id).lower() in ["gold_001", "gold"]:
        return "Gold"
    # 1. Check SQLite game_database
    db = open_db(world_id)
    if db:
        try:
            cursor = db.cursor()
            cursor.execute("SELECT name FROM game_database WHERE LOWER(id) = LOWER(?);", (str(item_id),))
            row = cursor.fetchone()
            if row and row[0]:
                return row[0]
        except Exception:
            pass
        finally:
            db.close()
    # 2. Check environment.json player or target inventory
    try:
        env_path = os.path.join(get_world_dir(world_id), "environment.json")
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8", errors="ignore") as ef:
                edata = json.load(ef)
                for it in edata.get("player", {}).get("inventory", []):
                    if it.get("id", "").lower() == str(item_id).lower():
                        return it.get("name", "")
                for it in edata.get("target", {}).get("inventory", []):
                    if it.get("id", "").lower() == str(item_id).lower():
                        return it.get("name", "")
    except Exception:
        pass
    # 3. Formatted fallback
    clean = str(item_id).replace("_", " ")
    return re.sub(r'\b\w', lambda m: m.group(0).upper(), clean)

def clean_dialogue_text(text, npc_name, world_id):
    if not text:
        return ""
    text = _npc_mind.clean_spoken(npc_name, text)  # npc-engine: broken-off self-introductions
    
    # 0. Strip leading speaker name prefixes including parenthesized roles ("Name (Guard): ", "[Name]: ", repeated)
    if npc_name:
        escaped_npc = re.escape(str(npc_name).strip())
        text = re.sub(rf'^(?:\s*\[?{escaped_npc}\]?\s*:\s*)+', '', text, flags=re.IGNORECASE)
        base_npc = re.sub(r'\s*\([^)]*\)\s*', ' ', str(npc_name)).strip()
        if base_npc and base_npc.lower() != str(npc_name).strip().lower():
            text = re.sub(rf'^(?:\s*\[?{re.escape(base_npc)}\]?\s*:\s*)+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^(?:\s*\[?[A-Za-z][A-Za-z0-9_\'\s().-]{1,64}\]?\s*:\s*)+', '', text)

    # 1. Remove @ and # (topic markers)
    text = text.replace('@', '').replace('#', '')
    
    # 2. Remove standalone case-insensitive "link" or "[link]" or "link "
    text = re.sub(r'\b[Ll]ink\b', '', text)
    text = text.replace('[]', '')
    
    # 3. Replace player placeholders (case-insensitive)
    try:
        p_name, p_race, _, p_class, p_faction = load_player_status_from_env_json(world_id)
        if not p_faction or p_faction == "None":
            p_faction = "No faction"
    except Exception:
        p_name, p_race, p_class, p_faction = "the player", "outlander", "adventurer", "none"
        
    # Rank, crime and place macros from vanilla dialogue ("Welcome, %NextPCRank.") — the panel
    # and NPC memories showed them raw (2026-11-30). The player's rank comes from their faction
    # entry ("Mages Guild (Associate)") when there is one.
    rank_match = re.search(r"\(([^()]+)\)", str(p_faction or ""))
    p_rank = rank_match.group(1).strip() if rank_match else "friend"
    text = re.sub(r'%nextpcrank\b', p_rank, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcrank\b', p_rank, text, flags=re.IGNORECASE)
    text = re.sub(r'%pccrimelevel\b', "your crimes", text, flags=re.IGNORECASE)
    text = re.sub(r'%cell\b', "here", text, flags=re.IGNORECASE)
    text = re.sub(r'%pcname\b', p_name, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcclass\b', p_class, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcrace\b', p_race, text, flags=re.IGNORECASE)
    text = re.sub(r'%pcfaction\b', p_faction, text, flags=re.IGNORECASE)
    
    # 4. Replace NPC placeholders
    text = re.sub(r'%name\b', npc_name, text, flags=re.IGNORECASE)
    text = re.sub(r'%class\b', "commoner", text, flags=re.IGNORECASE)
    text = re.sub(r'%race\b', "native", text, flags=re.IGNORECASE)
    text = re.sub(r'%faction\b', "faction", text, flags=re.IGNORECASE)
    text = re.sub(r'%rank\b', "rank", text, flags=re.IGNORECASE)
    
    # 5. Clean up spacing and trailing punctuation
    text = re.sub(r'\s+', ' ', text)
    text = text.strip()
    if text.startswith('"') and text.endswith('"') and len(text) > 2:
        text = text[1:-1].strip()
    return text

def clean_player_speech_text(text):
    if not text:
        return ""
    # 1. If text contains both Internal Monologue and Spoken Dialogue, extract only Spoken Dialogue
    spoken_match = re.search(r'(?:Spoken Dialogue|Spoken|Out Loud|Dialogue)\s*:\s*(.*)', text, flags=re.IGNORECASE | re.DOTALL)
    if spoken_match:
        text = spoken_match.group(1).strip()
    else:
        # Strip any leading Internal Monologue or Thinking blocks
        text = re.sub(r'(?:Internal Monologue|Inner Thoughts?|Thoughts?|Thinking)\s*:\s*.*?(?=(?:Spoken Dialogue|Spoken|Out Loud|Dialogue)\s*:|$)', '', text, flags=re.IGNORECASE | re.DOTALL).strip()
    
    # Strip <thought>...</thought> tags if any
    text = re.sub(r'<thought>.*?</thought>', '', text, flags=re.DOTALL | re.IGNORECASE).strip()
    
    # Strip any bracketed labels like [Thoughts], [Spoken], [Player], etc.
    text = re.sub(r'\[\s*(?:Thoughts?|Player|Spoken|Internal Monologue)?\s*:?\s*\]?', '', text, flags=re.IGNORECASE).strip()
    
    # Strip any remaining labels at the start
    text = re.sub(r'^(?:Internal Monologue|Inner Thoughts?|Thoughts?|Thinking|Spoken Dialogue|Spoken|Dialogue)\s*:\s*', '', text, flags=re.IGNORECASE).strip()
    
    # Strip markdown asterisks and parentheticals like *grumbles*, (chuckles)
    text = re.sub(r'\*[^*]+\*', '', text).strip()
    text = re.sub(r'\([^)]+\)', '', text).strip()
    text = text.strip('"\'')
    return text.strip()

def format_compact_json(obj, indent=2, level=0):
    """
    Formats JSON data with clean, compact inline formatting for short dicts and array items,
    reducing vertical line height dramatically while preserving human readability.
    """
    if isinstance(obj, (int, float, bool, type(None))):
        return json.dumps(obj)
    if isinstance(obj, str):
        return json.dumps(obj, ensure_ascii=False)

    ind = " " * (indent * level)
    ind_next = " " * (indent * (level + 1))

    if isinstance(obj, dict):
        if not obj:
            return "{}"
        is_simple = len(obj) <= 4 and all(not isinstance(v, (dict, list)) for v in obj.values())
        if is_simple:
            compact_str = "{ " + ", ".join(f'"{k}": {json.dumps(v, ensure_ascii=False)}' for k, v in obj.items()) + " }"
            if len(compact_str) <= 100:
                return compact_str

        items = []
        for k, v in obj.items():
            val_str = format_compact_json(v, indent, level + 1)
            items.append(f'{ind_next}"{k}": {val_str}')
        return "{\n" + ",\n".join(items) + "\n" + ind + "}"

    if isinstance(obj, list):
        if not obj:
            return "[]"
        items = [format_compact_json(item, indent, level + 1) for item in obj]
        all_inline = all("\n" not in item for item in items)
        if all_inline and sum(len(item) for item in items) <= 80:
            return "[ " + ", ".join(items) + " ]"

        return "[\n" + ",\n".join(f"{ind_next}{item}" for item in items) + "\n" + ind + "]"

    return json.dumps(obj, ensure_ascii=False)

def is_world_dir_populated(target_dir):
    """Return True only when legacy memory/world data (not merely an empty canonical DB) exists."""
    if not os.path.exists(target_dir):
        return False
    npc_dir = os.path.join(target_dir, "NPCs")
    if os.path.exists(npc_dir):
        try:
            if any(os.path.isdir(os.path.join(npc_dir, x)) for x in os.listdir(npc_dir)):
                return True
        except Exception:
            pass
    db_path = os.path.join(target_dir, "morrowind_ai.db")
    if os.path.exists(db_path):
        try:
            conn = sqlite3.connect(db_path, timeout=2.0)
            cur = conn.cursor()
            for tbl in ("character_memory", "action_logs", "quest_logs", "character_personality", "custom_quests"):
                try:
                    row = cur.execute(f"SELECT count(*) FROM {tbl}").fetchone()
                    if row and row[0] > 0:
                        conn.close()
                        return True
                except sqlite3.Error:
                    pass
            conn.close()
        except Exception:
            pass
    return False

def _attested_memory_parent(parent_world_id, *, active_ok=False):
    """Only a literal, explicit parent can supply state; loads require its frozen marker."""
    if not isinstance(parent_world_id, str) or not parent_world_id or parent_world_id != sanitize_world_id(parent_world_id):
        return ""
    if active_ok:
        return parent_world_id
    try:
        marker = Path(get_world_dir(parent_world_id)) / ".frozen"
        return parent_world_id if marker.read_text(encoding="utf-8").strip() == "locked" else ""
    except (OSError, UnicodeError):
        return ""


def ensure_world_state_inherited(world_id, parent_world_id=None, *, active_ok=False):
    """Inherit the exact frozen checkpoint; never adopt or fabricate a missing parent from an abandoned session."""
    if not world_id:
        return
    target_dir = get_world_dir(world_id)
    if not ensure_world_dir(target_dir) or is_world_dir_populated(target_dir):
        return
    parent_world_id = _attested_memory_parent(parent_world_id, active_ok=active_ok)
    if not parent_world_id or parent_world_id == world_id:
        return
    source_dir = get_world_dir(parent_world_id)
    if not os.path.exists(source_dir) or not is_world_dir_populated(source_dir):
        return
    print(f"[AI CORE HUB] Initializing new session snapshot '{world_id}' by inheriting state from parent save '{os.path.basename(source_dir)}'")
    copy_memory_folder(source_dir, target_dir, target_world_id=world_id, skip_existing_canonical=True)


def copy_memory_folder(src_dir, dst_dir, target_world_id=None, skip_existing_canonical=False):
    """Copy a world folder (save, load, inherit), then mark the copy's permanent-memory lineage: it sees
    the source's lines written so far, without copying any of them."""
    src_world = os.path.basename(os.path.normpath(src_dir))
    dst_world = target_world_id or os.path.basename(os.path.normpath(dst_dir))
    heard_memory.flush()
    captured = heard_memory.capture_lineage(src_world)
    _copy_memory_folder_files(src_dir, dst_dir, target_world_id, skip_existing_canonical)
    heard_memory.on_world_copied(src_world, dst_world, captured=captured)
    _world_call("world bookmark", _world.world_copied, src_world, dst_world)  # world-engine


def _copy_memory_folder_files(src_dir, dst_dir, target_world_id=None, skip_existing_canonical=False):
    # The caller already flushed and captured the lineage before the copy.
    os.makedirs(dst_dir, exist_ok=True)
    for item in os.listdir(src_dir):
        if item.startswith("."):
            continue
        # NEVER copy SQLite WAL/SHM/journal sidecars directly: sqlite3.backup() already
        # captures all committed WAL pages cleanly, whereas copying raw sidecars over a
        # separately-checkpointed destination DB corrupts SQLite ('file is not a database').
        if item.lower().endswith(("-wal", "-shm", "-journal")):
            continue
        s = os.path.join(src_dir, item)
        d = os.path.join(dst_dir, item)
        if os.path.isfile(s):
            if item in ("morrowind_ai.db", "sentient_core.db"):
                if item == "sentient_core.db" and skip_existing_canonical and os.path.exists(d):
                    continue
                try:
                    src_conn = sqlite3.connect(s, timeout=15.0)
                    dst_conn = sqlite3.connect(d, timeout=15.0)
                    try:
                        src_conn.backup(dst_conn)
                    finally:
                        dst_conn.close()
                        src_conn.close()
                except Exception:
                    try:
                        shutil.copy2(s, d)
                    except Exception:
                        pass
                if item == "morrowind_ai.db" and target_world_id:
                    mw_memory.rekey_world_db(d, target_world_id)
            else:
                try:
                    shutil.copy2(s, d)
                except Exception:
                    pass
        elif os.path.isdir(s) and item in ["NPCs", "Quests"]:
            try:
                shutil.copytree(s, d, dirs_exist_ok=True)
            except Exception:
                pass

def _record_active_world_marker(world_id, parent_world_id=None):
    """Persist the live active mutable session ID so the Web Control Panel follows loads/saves immediately."""
    if not world_id:
        return
    try:
        wdir = get_world_dir(world_id)
        worlds_root = os.path.dirname(wdir)
        os.makedirs(worlds_root, exist_ok=True)
        marker_path = os.path.join(worlds_root, ".active_world.json")
        tmp_path = marker_path + ".tmp"
        payload = {
            "world_id": str(world_id),
            "parent_world_id": str(parent_world_id or ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        with open(tmp_path, "w", encoding="utf-8") as mf:
            json.dump(payload, mf)
        os.replace(tmp_path, marker_path)
    except Exception as exc:
        print(f"[AI CORE WARNING] Failed to write .active_world.json: {exc}")


def handle_save_game(frozen_save_id, prev_session_id, new_session_id):
    """
    1. Freeze current session into frozen_save_id, rekey its SQLite rows, and mark .frozen.
       Preserve `sentient_core.db` in frozen_save_id when already checkpointed by `compat.py`.
    2. Initialize mutable new_session_id from frozen_save_id (rekeyed) for continuing gameplay.
    """
    frozen_dir = get_world_dir(frozen_save_id)
    prev_dir   = get_world_dir(prev_session_id) if prev_session_id else None
    if new_session_id and new_session_id == frozen_save_id:
        new_session_id = f"{frozen_save_id}_session_{int(time.time())}"
    new_dir    = get_world_dir(new_session_id) if new_session_id else None

    if prev_dir and os.path.exists(prev_dir) and prev_dir != frozen_dir:
        print(f"[AI CORE HUB] Freezing save checkpoint '{frozen_save_id}' from active session '{prev_session_id}'")
        copy_memory_folder(prev_dir, frozen_dir, target_world_id=frozen_save_id, skip_existing_canonical=True)
        try:
            with open(os.path.join(frozen_dir, ".frozen"), "w") as f:
                f.write("locked")
        except Exception:
            pass
    elif os.path.exists(frozen_dir):
        mw_memory.rekey_world_db(os.path.join(frozen_dir, "morrowind_ai.db"), frozen_save_id)
        try:
            with open(os.path.join(frozen_dir, ".frozen"), "w") as f:
                f.write("locked")
        except Exception:
            pass
    
    if new_dir and new_dir != frozen_dir and os.path.exists(frozen_dir):
        print(f"[AI CORE HUB] Initializing post-save active session '{new_session_id}'")
        copy_memory_folder(frozen_dir, new_dir, target_world_id=new_session_id, skip_existing_canonical=False)
        _record_active_world_marker(new_session_id, frozen_save_id)

def update_environment_from_payload(world_id, request_data):
    if not world_id:
        return
    world_dir = get_world_dir(world_id)
    if os.path.exists(os.path.join(world_dir, ".frozen")):
        return
    parent_world_id = request_data.get("parent_world_id")
    ensure_world_state_inherited(world_id, parent_world_id)
    os.makedirs(world_dir, exist_ok=True)
    
    env_path = os.path.join(world_dir, "environment.json")

    # Load existing single-snapshot environment to avoid stripping rich data on partial updates
    existing_env = {}
    if os.path.exists(env_path):
        try:
            with open(env_path, 'r', encoding='utf-8') as evf:
                existing_env = json.load(evf)
        except Exception:
            pass
    existing_player = existing_env.get("player") if isinstance(existing_env.get("player"), dict) else {}

    incoming_player  = request_data.get("player_data")
    nearby_entities  = request_data.get("nearby_entities")
    incoming_target  = request_data.get("target_data")

    # 1. Merge player state into unified environment snapshot
    final_player = dict(existing_player)
    if isinstance(incoming_player, dict) and incoming_player:
        is_full_player_snapshot = ("health" in incoming_player and "skills" in incoming_player)
        for k, v in incoming_player.items():
            if is_full_player_snapshot and v is not None:
                # Full snapshot from game engine: allow empty lists (e.g. unequipped all gear)
                # and zero values (e.g. bounty cleared to 0) to overwrite stale cached values.
                final_player[k] = v
            elif v is not None and v != "" and v != {} and v != []:
                final_player[k] = v
            elif k not in final_player:
                final_player[k] = v

    # Sanitize engine-generated class identifier (e.g. "Generated:0xf2")
    p_class = str(final_player.get("class") or "").strip()
    if p_class.lower().startswith("generated:") or not p_class:
        final_player["class"] = "Adventurer"

    if final_player:
        factions = final_player.get("factions")
        full_snapshot = isinstance(incoming_player, dict) and "health" in incoming_player and "skills" in incoming_player
        if isinstance(factions, list) and (factions or full_snapshot):
            db = open_db(world_id)
            if db:
                cursor = db.cursor()
                try:
                    if full_snapshot:
                        # A full engine snapshot lists every faction the player belongs to; any
                        # faction it no longer lists was left (or the save predates joining it).
                        current_names = set()
                        for f in factions:
                            if isinstance(f, dict):
                                current_names.add(str(f.get("name") or f.get("id") or "").strip().lower())
                            elif isinstance(f, str):
                                current_names.add(re.sub(r"\s*\(.*\)\s*$", "", f).strip().lower())
                        for (fname,) in cursor.execute(
                            "SELECT faction_name FROM player_factions WHERE world_id = ? AND is_custom = 0 AND status = 'joined';",
                            (world_id,),
                        ).fetchall():
                            if str(fname).strip().lower() not in current_names:
                                cursor.execute(
                                    "UPDATE player_factions SET status = 'left' WHERE world_id = ? AND faction_name = ?;",
                                    (world_id, fname),
                                )
                    for f in factions:
                        f_id = None
                        f_rank_label = "Member"
                        if isinstance(f, dict):
                            f_id = f.get("name") or f.get("id")
                            r_name = str(f.get("rank_name") or "").strip()
                            f_rank = f.get("rank", 0)
                            f_rank_label = r_name or f"Rank {f_rank}"
                        elif isinstance(f, str) and f.strip():
                            m_fac = re.match(r"^(.*?)\s*\((.*?)\)\s*$", f.strip())
                            if m_fac:
                                f_id, f_rank_label = m_fac.group(1).strip(), m_fac.group(2).strip()
                            else:
                                f_id = f.strip()
                        if f_id:
                            cursor.execute("""INSERT OR REPLACE INTO player_factions 
                                             (world_id, faction_name, rank_name, is_custom, status)
                                             VALUES (?, ?, ?, 0, 'joined')""",
                                           (world_id, str(f_id), str(f_rank_label)))
                    db.commit()
                except Exception as fe:
                    print(f"[AI CORE ERROR] Failed to update player factions: {fe}")
                db.close()

    # 2. Separate actors from non-actor environment objects
    actors_list = []
    env_objects_list = []
    has_explicit_nearby = isinstance(nearby_entities, list)
    if has_explicit_nearby:
        for ent in nearby_entities:
            if isinstance(ent, dict):
                e_type = ent.get("type", "")
                if "NPC" in e_type or "Creature" in e_type or ent.get("stats"):
                    actors_list.append(ent)
                else:
                    env_objects_list.append(ent)
    else:
        env_objects_list = existing_env.get("cell_objects", [])

    existing_target = existing_env.get("target") if isinstance(existing_env.get("target"), dict) else {}
    final_target = dict(existing_target)
    if isinstance(incoming_target, dict) and incoming_target:
        final_target = incoming_target

    # 3. Write single unified environment.json snapshot (eliminates legacy player_tracker/entity_tracker writes)
    active_cell = request_data.get("active_cell") or final_player.get("cell") or existing_env.get("active_cell") or "Unknown Cell"
    weather = request_data.get("weather") or final_player.get("weather") or existing_env.get("weather")
    game_time = request_data.get("game_time") or final_player.get("game_time") or existing_env.get("game_time")
    tracked_nearby = list(nearby_entities) if has_explicit_nearby else existing_env.get("nearby_entities", [])
    if not has_explicit_nearby and not tracked_nearby:
        tracked_nearby = list(actors_list) + list(env_objects_list)
    env_payload = {
        "active_cell": active_cell,
        "weather": weather,
        "game_time": game_time,
        "player": final_player,
        "target": final_target,
        "nearby_entities": tracked_nearby,
        "cell_objects": env_objects_list
    }
    try:
        # Write to a temp file and swap it in, so a reader on another thread never sees a half-written
        # (empty) environment.json ("Expecting value: line 1 column 1").
        env_text = format_compact_json(env_payload)
        tmp_path = f"{env_path}.tmp_{threading.get_ident()}"
        with open(tmp_path, 'w', encoding='utf-8') as evf:
            evf.write(env_text)
        for attempt in range(60):
            try:
                os.replace(tmp_path, env_path)
                break
            except PermissionError:
                # Windows refuses the swap while a reader has the file open; readers only hold it for a
                # moment, so retry for up to ~1 s before falling back to a plain overwrite.
                if attempt == 59:
                    with open(env_path, 'w', encoding='utf-8') as evf:
                        evf.write(env_text)
                    os.remove(tmp_path)
                else:
                    time.sleep(0.015)
    except Exception as e:
        print(f"[AI CORE ERROR] Failed to write environment.json: {e}")

    # Record live LOS+detection sightings for 3-tier eavesdrop memory
    try:
        record_sightings_from_payload(world_id, request_data)
    except Exception as sight_err:
        print(f"[AI CORE WARNING] Failed to record player sightings: {sight_err}")

    # Scan and queue newly discovered nearby entities for batch personality pre-generation
    try:
        discovery_entities = list(nearby_entities) if isinstance(nearby_entities, list) else []
        if isinstance(incoming_target, dict) and incoming_target:
            discovery_entities.append(incoming_target)
        discover_and_queue_nearby_entities(world_id, discovery_entities, active_cell)
    except Exception as disc_err:
        print(f"[AI CORE ERROR] Failed to discover/queue nearby entities: {disc_err}")

def sanitize_world_id(raw_world_id):
    if not raw_world_id or not isinstance(raw_world_id, str):
        return "world_Traveler"
    w = raw_world_id.strip()
    if w in ["", "default", "world_", "world_unknown", "world_default"]:
        return "world_Traveler"
    if not w.startswith("world_"):
        w = "world_" + w
    w = re.sub(r'[^a-zA-Z0-9_]', '_', w)
    return w

_LIVE_MAP_ROOT = Path(os.environ["SENTIENT_GAME_ROOT"])
_LIVE_MAP_DATA = _LIVE_MAP_ROOT / "Data Files" / "scripts" / "sentient_morrowind"


def _live_map():
    from sentient_core import live_map

    cache = "map_cache_openmw" if _GROUNDING_SELECTION and _GROUNDING_SELECTION.runtime == "openmw" else "map_cache"
    return live_map.service(_LIVE_MAP_ROOT, _LIVE_MAP_DATA / cache, grounding=_GROUNDING_SELECTION)



_dialogue_interrupts = fieldcraft.DialogueTurns()


def _feature_turn(request, observation, npc_id, speaker, memory, text):
    m = _npc_mind.mind()
    target = observation.get("target") or {}
    raw_target = request.get("target_data") or {}
    social_id = fieldcraft.name_key(fieldcraft.actor_ref(raw_target) or request.get("instance_id") or npc_id)
    player = observation.get("player") or {}
    place = (observation.get("location") or {}).get("cell") or player.get("cell") or ""
    busy = any(row.get(key) for row in (request, raw_target, player) for key in ("in_combat", "hostile"))
    score = 50
    notes = []
    if m:
        _npc_mind.safe(m.observe_social, social_id, speaker.name, place, memory.get("short_term") or ())
        score = _npc_mind.safe(m.social_turn, social_id, text, target.get("disposition"), default=50)
        notes.extend(_npc_mind.safe(m.social_news, social_id, place, target.get("disposition"), default=[]))
    notes.append(fieldcraft.relationship_cue(score))
    companion = None
    feature_action = None
    cue = ""
    destination = fieldcraft.guide_destination(text)
    parley, toll = fieldcraft.truce_request(text)
    entry = fieldcraft.journal_note(text)
    if entry is not None:
        if m:
            _npc_mind.safe(m.journal_note, "Player note", speaker.name, place, entry)
        cue = "Briefly acknowledge that the player's note was written in the memory journal."
    elif destination is not None:
        cue = fieldcraft.local_guide(destination, observation) if not busy and score >= 40 else (
            "Decline to guide the player. Do not start a fight or take any other action."
        )
        if destination and request.get("can_guide_actor") is True and not busy and score >= 40:
            matches = [
                row for row in request.get("nearby_entities") or () if isinstance(row, dict)
                and fieldcraft.name_key(row.get("name")) == fieldcraft.name_key(destination)
                and fieldcraft.actor_ref(row) and not row.get("in_combat")
                and fieldcraft.distance_to_player(row) <= 650
            ]
            if len(matches) == 1:
                feature_action = {"action": "guide_to_actor", "destination_ref": fieldcraft.actor_ref(matches[0])}
                cue = f"Tell the player to follow you to {destination}."
    elif parley:
        ref = fieldcraft.actor_ref(raw_target) or request.get("instance_id", "")
        cue = ("The player offered a toll. Decline the coin. Do not say safe passage was granted."
               if toll else "Acknowledge their attempt to negotiate without promising that guards, combat AI, or faction rules will change.")
        if (request.get("can_parley") is True and ref and fieldcraft.accepts_truce(text, score, False)
                and (toll is None or fieldcraft.commits_toll(text))):
            feature_action = {"action": "negotiated_truce", "ref": ref, "value": toll or 0}
            cue = "Tell the player to stand down. Do not say the fight is already over or that money has changed hands."
        elif toll and request.get("can_parley") is True and not fieldcraft.commits_toll(text):
            cue = "No payment has changed hands. Ask the player to say they will pay if they mean to commit."
        elif not busy and toll is None and score >= 55:
            cue = "The player is asking to pass. Make room socially if your role permits it. Make no promises about locks, guards, or legal access."
    elif fieldcraft.invitation(text):
        if not busy:
            companion = fieldcraft.invited_actor(text, request, fieldcraft.actor_ref(raw_target) or request.get("instance_id", ""), speaker.name)
        cue = ("The invited person can hear you. Give a short acknowledgment and leave the next line for them."
               if companion else "The invited person is unavailable or ambiguous. Say so briefly without speaking for them.")
    if cue:
        notes.append(cue + " Speak only, without action or inventory tags.")
    return notes, cue, companion, place, feature_action


def _companion_comment(api_key, model_name, world_id, request, companion, speaker, topic, reply, stop):
    name = str(companion.get("name") or "").strip()
    ref = fieldcraft.actor_ref(companion)
    base = str(companion.get("id") or companion.get("npc_id") or "")
    kind = str(companion.get("type") or companion.get("entity_type") or "NPC")
    if not gameplay.creature_can_talk(entity_type=kind, record_id=base, name=name):
        return None
    canon = prompt_generator.get_canonical_npc_lore(base.split("#", 1)[0], name) or {}
    stats = companion.get("stats") or {}
    role = companion.get("class") or stats.get("class") or canon.get("class") or "traveler"
    canon_text = canon.get("home_details") or canon.get("description") or ""
    recent = load_memory(world_id, f"{base}#{ref}").get("permanent_entries") or []
    system = (
        f"You are {name}, a {role}, a living participant nearby in this game's world. {str(canon_text)[:300]} "
        f"Your own established memories: {json.dumps(recent[-3:], ensure_ascii=False)[:420]}. "
        "The player invited you to weigh in. Reply in one brief spoken sentence in your own voice. "
        "Do not impersonate anyone else, claim to know private matters, or use inventory or action tags."
    )
    question = f"Player: {topic}\n{speaker.name}: {reply}"
    spoken = call_gemini_api(api_key, model_name, system, [{"role": "user", "text": question}],
                             max_tokens=75, should_stop=stop)
    if stop() or not spoken:
        return None
    spoken, _ = parse_engine_action_tags(spoken)
    spoken = re.sub(r"\[[^\]]*\]", "", spoken)
    spoken = clean_dialogue_text(spoken.splitlines()[0] if spoken.splitlines() else "", name, world_id)
    spoken = lore_check.validate(spoken, name, world_id, request)
    if not spoken:
        return None
    item = {"speaker": name, "speaker_id": ref, "text": spoken[:300], "invited_companion": True}
    if sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request.get("voice_enabled", True):
        try:
            audio = sentient_voice.generate_npc_speech(
                item["text"], npc_name=name, race=companion.get("race") or stats.get("race") or canon.get("race") or "",
                gender=companion.get("gender") or stats.get("gender") or canon.get("gender") or "m",
                npc_id=base.split("#", 1)[0], voice_type=companion.get("voice_type") or None,
                req_id=f"{request.get('request_id', 'request')}_companion",
            )
            if audio:
                item["audio_file"] = audio
                item["audio_duration"] = sentient_voice.get_audio_duration_seconds(audio)
        except Exception as exc:
            print(f"[AI VOICE WARNING] Companion voice: {exc}")
    return item


def process_request(api_key, model_name, payload):
    if isinstance(payload, dict):
        payload = json.dumps(payload, ensure_ascii=False)
    is_interactive = False
    is_vision_chat = False
    req_obj = None
    try:
        req_obj = json.loads(payload) if isinstance(payload, str) else payload
        cmd = req_obj.get("command") if isinstance(req_obj, dict) else None
        is_vision_chat = str(cmd or "").lower() in {"dialogue", "listen_to_conversation", "player_speak", "player_thoughts"}
        if cmd in ["sync_environment", "record_event", "record_dialogue", "load_game", "quickload", "save_game", "save_checkpoint", "quicksave", "fork", "background_vision", "vision_observation", "radiant_conversation", "ambient_bark", "ping", "test", "shutdown", "listen_for_speech", "cancel_microphone_listen", "play_host_audio", "character_sheet", "player_pose"]:
            is_interactive = False
        else:
            is_interactive = True
    except Exception:
        is_interactive = False

    # mw_ipc records the canonical contract immediately before invoking this
    # handler. Attach it to the request so environment tracking and prompt
    # construction consume the same normalized observation instead of a second
    # lossy parse of engine-specific fields.
    if isinstance(req_obj, dict):
        for key in ("request_id", "requestId", "event_id", "eventId", "id"):
            request_id = req_obj.get(key)
            if request_id:
                canonical_context = mw_ipc.consume_canonical_context(str(request_id))
                if canonical_context:
                    req_obj = dict(req_obj)
                    req_obj["_canonical_context"] = canonical_context
                    payload = json.dumps(req_obj, ensure_ascii=False)
                break

    if is_vision_chat and isinstance(req_obj, dict):
        # Make the no-vision-during-chat rule explicit at the final handler
        # boundary as well as inside the canonical adapter.
        req_obj = dict(req_obj)
        for key in ("image", "images", "screenshot", "screenshots", "vision", "vision_frame"):
            req_obj.pop(key, None)
        payload = json.dumps(req_obj, ensure_ascii=False)

    interrupt = None
    if isinstance(req_obj, dict) and req_obj.get("command") in {"dialogue", "load_game", "quickload", "fork"}:
        interrupt = _dialogue_interrupts.begin(sanitize_world_id(req_obj.get("world_id", "default")))
    if is_vision_chat:
        _vision_gate.begin_chat()
    if is_interactive:
        begin_interactive_request()

    try:
        response = _process_request_impl(api_key, model_name, payload)
        _log_core_shadow(req_obj, response)
        return response
    except StreamStopped:
        return json.dumps({"done": True, "status": "skipped", "reason": "interrupted"})
    except Exception as e:
        print(f"[AI CORE ERROR] Exception in process_request: {e}")
        import traceback
        traceback.print_exc()
        return json.dumps({"reply": "*(An error occurred in the AI daemon. Please send daemon_debug.log to the developer for examination.)*"})
    finally:
        _dialogue_interrupts.finish(interrupt)
        if is_vision_chat:
            _vision_gate.end_chat()
        if is_interactive:
            end_interactive_request()

def _process_request_impl(api_key, model_name, payload):
    try:
        request_data = json.loads(payload)
    except json.JSONDecodeError:
        print("[AI CORE ERROR] Invalid JSON payload received.")
        return json.dumps({"reply": "*(Arcane static rings in your ears. The message was garbled.)*"})
        
    command = request_data.get("command")
    if command == "shutdown":
        print("[AI CORE HUB] Received remote shutdown request. Exiting...")
        global should_shutdown
        should_shutdown = True
        return json.dumps({"status": "shutdown_ok"})
        
    if command == "player_pose":
        _world.note_interior(request_data)
        from sentient_core import live_map

        pose = request_data.get("pose")
        if isinstance(pose, dict):
            key = sanitize_world_id(request_data.get("world_id", "default"))
            _cloud_scene_cell[key] = (bool(pose.get("interior")), pose.get("cell_name"),
                                     pose.get("gx"), pose.get("gy"))
        who = live_map.character_key(request_data.get("world_id"))
        worlds = _LIVE_MAP_DATA / "worlds"
        live_map.write_pose(worlds / ".live_pose.json", pose, request_data.get("actors"), who=who)
        if isinstance(pose, dict):
            _live_map().note_pose(pose, who, worlds / ".map_seen.json")
        return json.dumps({"status": "ok"})

    world_id = sanitize_world_id(request_data.get("world_id", "default"))
    raw_parent_world_id = request_data.get("parent_world_id")
    saving_checkpoint = command in ("save_game", "save_checkpoint", "quicksave")
    parent_world_id = _attested_memory_parent(raw_parent_world_id, active_ok=saving_checkpoint)
    if raw_parent_world_id and not parent_world_id:
        # Keep invalid parent IDs out of the NPC and world recorders as well as legacy inheritance.
        request_data = dict(request_data)
        request_data["parent_world_id"] = ""
        print("[AI CORE HUB] Unattested parent checkpoint ignored; no borrowed future state")
    ensure_world_state_inherited(world_id, parent_world_id, active_ok=saving_checkpoint)
    _npc_mind_world(command, world_id, parent_world_id, request_data)  # npc-engine: per-save NPC state
    request_data["_scene_interior"] = _world.interior_for(request_data)
    _world_call("world observe", _world.observe_request, world_id, parent_world_id, request_data)  # world-engine
    custom_sys_prompt = request_data.get("system_prompt", "")
    
    if command == "ping" or command == "test":
        print("[AI CORE HUB] Received ping/test request from client successfully!")
        return json.dumps({"status": "ok", "reply": "Connection test successful! Backend is fully operational."})

    if command == "cancel_microphone_listen":
        try:
            sentient_voice.cancel_microphone_listen()
        except Exception:
            pass
        return json.dumps({"status": "cancelled"}, ensure_ascii=False)

    if command == "character_sheet":
        # OpenMW cannot write files, so its character sheet arrives here; MWSE writes the same
        # file itself. The Control Panel reads it. Atomic swap so a reader never sees half a file.
        sheet = request_data.get("sheet")
        if isinstance(sheet, dict):
            try:
                world_dir = get_world_dir(world_id)
                os.makedirs(world_dir, exist_ok=True)
                target = os.path.join(world_dir, "character_sheet.json")
                tmp = f"{target}.tmp_{threading.get_ident()}"
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(sheet, fh, ensure_ascii=False)
                os.replace(tmp, target)
            except Exception as sheet_err:
                print(f"[AI CORE WARNING] Could not store the character sheet: {sheet_err}")
        return json.dumps({"status": "ok"})

    if command == "play_host_audio":
        audio_rel = str(request_data.get("audio_file") or "").strip()
        ok_play = sentient_voice.play_host_audio_async(audio_rel)
        return json.dumps({"status": "ok" if ok_play else "skipped"}, ensure_ascii=False)

    if command == "listen_for_speech":
        try:
            _require_local_whisper()
            def on_capture_started():
                console.feed("Listening...", "quiet", log=False)
                mw_ipc.emit_status({"listening": True})
            audio_path = sentient_voice.listen_for_speech_auto_vad(
                str(request_data.get("request_id") or "vad"),
                max_wait_for_speech_seconds=float(request_data.get("timeout") or 12.0),
                on_listening=on_capture_started,
            )
            if not audio_path:
                return json.dumps({"status": "no_speech", "transcript": ""}, ensure_ascii=False)
            transcript = sentient_voice.transcribe_audio(audio_path, recover=_require_local_whisper, hands_free=True)
            p_name_sub = str(request_data.get("player_name") or "").strip()
            if not p_name_sub:
                p_name_sub = load_player_status_from_env_json(world_id)[0]
            if not p_name_sub or p_name_sub == "the player":
                p_name_sub = "Player"
            return json.dumps({
                "status": "ok",
                "transcript": transcript,
                "subtitle": {"speaker": p_name_sub, "text": transcript},
            }, ensure_ascii=False)
        except Exception as voice_error:
            err_str = str(voice_error)
            if "empty transcript" in err_str.lower():
                return json.dumps({"status": "no_speech", "transcript": ""}, ensure_ascii=False)
            print(f"[AI VOICE ERROR] Hands-free VAD listen failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": err_str,
                "reply": ("Whisper speech input unavailable." if "whisper" in err_str.lower() else "Microphone capture unavailable."),
            }, ensure_ascii=False)

    if command == "record_microphone_start":
        try:
            recording_path = sentient_voice.start_microphone_recording(str(request_data.get("request_id") or "toggle"))
            console.feed("Listening...", "quiet", log=False)
            return json.dumps({"status": "recording", "audio_path": recording_path}, ensure_ascii=False)
        except Exception as voice_error:
            print(f"[AI VOICE ERROR] Toggle-to-talk start failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": str(voice_error),
                "reply": "Microphone unavailable; no fallback capture service is configured.",
            }, ensure_ascii=False)

    if command == "record_microphone_stop":
        try:
            audio_path = sentient_voice.stop_microphone_recording()
            transcript = sentient_voice.transcribe_audio(audio_path, recover=_require_local_whisper)
            p_name_sub = str(request_data.get("player_name") or "").strip()
            if not p_name_sub:
                p_name_sub = load_player_status_from_env_json(world_id)[0]
            if not p_name_sub or p_name_sub == "the player":
                p_name_sub = "Player"
            return json.dumps({
                "status": "ok",
                "transcript": transcript,
                "subtitle": {"speaker": p_name_sub, "text": transcript},
            }, ensure_ascii=False)
        except Exception as voice_error:
            print(f"[AI VOICE ERROR] Toggle-to-talk stop/transcription failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": str(voice_error),
                "reply": "Voice input unavailable; no fallback speech service is configured.",
            }, ensure_ascii=False)

    if command == "transcribe_audio":
        try:
            transcript = sentient_voice.transcribe_audio(str(request_data.get("audio_path") or ""), recover=_require_local_whisper)
            p_name_sub = str(request_data.get("player_name") or "").strip()
            if not p_name_sub:
                p_name_sub = load_player_status_from_env_json(world_id)[0]
            if not p_name_sub or p_name_sub == "the player":
                p_name_sub = "Player"
            return json.dumps({
                "status": "ok",
                "transcript": transcript,
                "subtitle": {"speaker": p_name_sub, "text": transcript},
            }, ensure_ascii=False)
        except Exception as voice_error:
            print(f"[AI VOICE ERROR] Toggle-to-talk transcription failed: {voice_error}")
            return json.dumps({
                "status": "error",
                "error": str(voice_error),
                "reply": "Voice input unavailable; no fallback speech service is configured.",
            }, ensure_ascii=False)

    if command in {"background_vision", "vision_observation"}:
        context = request_data.get("_canonical_context") or {}
        if context.get("vision_blocked"):
            return json.dumps({
                "status": "paused",
                "reply": "Background vision paused while an active conversation is running.",
            }, ensure_ascii=False)
        observation_id = str(request_data.get("request_id") or request_data.get("event_id") or f"vision_{int(time.time() * 1000)}")
        observation = BackgroundVisionObservation(
            observation_id=observation_id,
            captured_at=str(request_data.get("captured_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
            cell=str(request_data.get("active_cell") or request_data.get("cell") or "unknown cell"),
            summary=str(request_data.get("summary") or request_data.get("description") or ""),
            entities=tuple(str(item) for item in (request_data.get("entities") or []) if str(item).strip()),
            confidence=float(request_data.get("confidence") or 0.0),
        )
        if not _vision_gate.complete_background_probe(observation):
            return json.dumps({"status": "paused", "reply": "Background vision is paused during dialogue."}, ensure_ascii=False)
        vision_path = os.path.join(get_world_dir(world_id), "background_vision.json")
        try:
            os.makedirs(os.path.dirname(vision_path), exist_ok=True)
            with open(vision_path, "w", encoding="utf-8") as vf:
                json.dump(observation.to_context(), vf, ensure_ascii=False, indent=2)
        except Exception as vision_error:
            return json.dumps({"status": "error", "error": str(vision_error)}, ensure_ascii=False)
        return json.dumps({"status": "ok", "vision": observation.to_context()}, ensure_ascii=False)
    
    if command in ["load_game", "quickload", "sync_environment"]:
        if command in ["load_game", "quickload"]:
            try:
                mw_ipc.update_chat_layout()  # OpenMW saves the dialogue window position on exit
            except Exception:
                pass
            # Vision §10: invalidate stale conversation caches & discard abandoned background pregen jobs on load
            _conversations.clear()
            clear_lessons()
            with _ambient_bark_lock:
                _ambient_bark_last.clear()
            clear_recent_player_sightings(world_id)
            dm_director.reset_listen_scene_history(world_id)
            if parent_world_id:
                clear_recent_player_sightings(parent_world_id)
                dm_director.reset_listen_scene_history(parent_world_id)
            with PREGEN_LOCK:
                PENDING_PREGEN_QUEUE[:] = [c for c in PENDING_PREGEN_QUEUE if c.get("world_id") == world_id]
        check_and_import_game_database(world_id)
        check_and_import_custom_lore(world_id)
        update_environment_from_payload(world_id, request_data)
        mw_memory.export_active_actor_names(world_id)
        _record_active_world_marker(world_id, parent_world_id)
        print(f"[AI CORE HUB] Activated active playing session '{world_id}' (Parent Save: '{parent_world_id}')")
        if command != "sync_environment":
            player = request_data.get("player_data") or {}
            where = f" in {player['cell']}" if player.get("cell") else ""
            console.feed(f"Game loaded: {player.get('name') or 'your character'}{where}.", log=False)
        return json.dumps({"status": "ok"})

    if command in ["save_game", "save_checkpoint", "quicksave"]:
        frozen_save_id  = world_id
        prev_session_id = sanitize_world_id(request_data.get("parent_world_id")) if request_data.get("parent_world_id") else None
        raw_new_sess    = request_data.get("new_session_id")
        new_session_id  = sanitize_world_id(raw_new_sess) if raw_new_sess else None
        # Update live session environment BEFORE freezing so the checkpoint captures up-to-the-second state
        if prev_session_id and prev_session_id != frozen_save_id:
            update_environment_from_payload(prev_session_id, request_data)
        handle_save_game(frozen_save_id, prev_session_id, new_session_id)
        if new_session_id and new_session_id != frozen_save_id:
            check_and_import_game_database(new_session_id)
            check_and_import_custom_lore(new_session_id)
            update_environment_from_payload(new_session_id, request_data)
            mw_memory.export_active_actor_names(new_session_id)
            _record_active_world_marker(new_session_id, frozen_save_id)
        console.feed("Game saved; memories saved with it.", "quiet", log=False)
        return json.dumps({"status": "ok"})

    if command == "fork":
        old_world_id = sanitize_world_id(request_data.get("old_world_id", "default"))
        new_world_id = sanitize_world_id(request_data.get("new_world_id"))
        _conversations.clear()
        clear_lessons()
        with _ambient_bark_lock:
            _ambient_bark_last.clear()
        clear_recent_player_sightings(old_world_id)
        clear_recent_player_sightings(new_world_id)
        dm_director.reset_listen_scene_history(old_world_id)
        dm_director.reset_listen_scene_history(new_world_id)
        with PREGEN_LOCK:
            PENDING_PREGEN_QUEUE[:] = [c for c in PENDING_PREGEN_QUEUE if c.get("world_id") == new_world_id]
        fork_world_memories(old_world_id, new_world_id)
        mw_memory.export_active_actor_names(new_world_id)
        _record_active_world_marker(new_world_id, old_world_id)
        return json.dumps({"status": "ok"})
        
    check_and_import_game_database(world_id)
    check_and_import_custom_lore(world_id)
    
    if command == "record_event":
        if request_data.get("room_arrival") is not None and _grounded_room_arrival(world_id, request_data):
            update_environment_from_payload(world_id, request_data)
            return json.dumps({"status": "ok"})
        event_text = request_data.get("event")
        _world_call("world event", _world.event_text, world_id, event_text, request_data)  # world-engine
        update_environment_from_payload(world_id, request_data)

        action_log = load_action_log(world_id)
        if event_text:
            action_log["short_term"].append(event_text)
            mind = _npc_mind.mind()
            if mind and isinstance(event_text, str) and (" was killed by " in event_text or " was arrested " in event_text):
                scene = _dialogue_observation(request_data)
                place = (scene.get("location") or {}).get("cell") or (scene.get("player") or {}).get("cell") or ""
                # Associate the public event with a living nearby witness reported by the engine.
                witnesses = [
                    row for row in scene.get("nearby_entities") or ()
                    if row.get("kind") == "npc" and row.get("alive") is not False
                    and fieldcraft.distance_to_player(row) <= 350 and row.get("name")
                    and (row.get("line_of_sight") or {}).get("visible") is not False
                    and row["name"].casefold() not in event_text.casefold()
                ]
                if place and witnesses:
                    witness = min(witnesses, key=fieldcraft.distance_to_player)
                    ref = fieldcraft.actor_ref(witness.get("source_payload") or {}) or witness.get("id")
                    _npc_mind.safe(mind.observe_social, fieldcraft.name_key(ref), witness["name"], place, (), [(event_text, place)])
            if isinstance(event_text, str) and event_text.startswith("Quest Journal Updated:"):
                journal_body = event_text[len("Quest Journal Updated:"):].strip()
                if journal_body:
                    if mind:
                        _npc_mind.safe(mind.journal_note, "Quest", "", request_data.get("active_cell") or "", journal_body)
                    quest_log = load_quest_log(world_id)
                    j_entry = f"Journal: {journal_body}"
                    if j_entry not in quest_log.get("short_term", []):
                        quest_log.setdefault("short_term", []).append(j_entry)
                        save_quest_log(world_id, quest_log)
                        print(f"[AI CORE JOURNAL] Recorded engine journal entry: {journal_body[:120]}")
            elif isinstance(event_text, str) and (" was killed by " in event_text or " drowned in " in event_text):
                dm_director.record_world_chronicle(world_id, event_text, scope="local")
                if " was killed by " in event_text:
                    dm_director.update_player_legend(world_id, deed=event_text)
        
        def _bg_event_compress():
            try:
                handle_action_compression(api_key, model_name, world_id, action_log, custom_sys_prompt)
                save_action_log(world_id, action_log)
            except Exception as e_act:
                print(f"[AI CORE ERROR] Background action compression error: {e_act}")
                
        bg_executor.submit(_bg_event_compress)
        return json.dumps({"status": "ok"})
        
    if command == "record_dialogue":
        npc_id = request_data.get("npc_id")
        npc_name = request_data.get("npc", "NPC")
        prompt_text = request_data.get("prompt")
        reply_text = request_data.get("reply")
        # Vanilla lines arrive with a dialogue-type label ("Voice", "Greeting", "Dialogue")
        # instead of something the player said. Those labels must never be stored as player
        # speech: that fed the word "Voice" into every NPC's memory (fixed 2026-11-30).
        line_kind = str(request_data.get("kind") or "").strip().lower()
        if mw_memory.is_vanilla_prompt_label(prompt_text):
            line_kind = line_kind or str(prompt_text).strip().lower()
            prompt_text = ""

        if not npc_id:
            print("[AI CORE ERROR] record_dialogue missing npc_id!")
            raise ValueError("npc_id is required for record_dialogue")

        if line_kind in ("voice", "hello", "idle", "intruder", "thief", "attack", "hit", "flee"):
            # Idle barks are automatic engine voice lines, not conversation.
            return json.dumps({"status": "ok", "skipped": "vanilla_bark"})

        try:
            update_environment_from_payload(world_id, request_data)
            cleaned_prompt = clean_dialogue_text(prompt_text, npc_name, world_id)
            cleaned_reply = clean_dialogue_text(reply_text, npc_name, world_id)

            npc_mem = load_memory(world_id, npc_id)
            if cleaned_prompt:
                npc_mem["short_term"].append({"role": "user", "text": cleaned_prompt})
            if cleaned_reply:
                npc_mem["short_term"].append({"role": "model", "text": cleaned_reply})
            handle_compression(api_key, model_name, world_id, npc_name, npc_mem, False)
            save_memory(world_id, npc_id, npc_mem)

            # Record this vanilla conversation in the global Action Log if not already present
            if cleaned_reply:
                action_log = load_action_log(world_id)
                recent_entries = action_log.get("short_term", [])[-5:]
                if not any(cleaned_reply in existing_entry for existing_entry in recent_entries):
                    p_name, _, _, _, _ = load_player_status_from_env_json(world_id)
                    if cleaned_prompt:
                        action_text = f"{p_name} spoke with {npc_name} about '{cleaned_prompt}', who responded: \"{cleaned_reply}\""
                    elif line_kind == "greeting":
                        action_text = f"{npc_name} greeted {p_name}: \"{cleaned_reply}\""
                    else:
                        action_text = f"{npc_name} said to {p_name}: \"{cleaned_reply}\""
                    action_log["short_term"].append(action_text)
                    handle_action_compression(api_key, model_name, world_id, action_log, custom_sys_prompt)
                    save_action_log(world_id, action_log)
        except Exception as e:
            print(f"[AI CORE ERROR] Failed to record dialogue to SQLite/Log: {e}")
            import traceback
            traceback.print_exc()
            raise e
            
        return json.dumps({"status": "ok"})
        
    update_environment_from_payload(world_id, request_data)

    # NPC voices still loading (about a minute after launch): no NPC may speak without its voice. Background
    # talk waits silently (the game shows "NPC voices are loading" from voice_status.json); anything the player
    # started gets a clear "please wait" notice instead.
    if request_data.get("voice_enabled") is not False:
        voice_wait = sentient_voice.voice_loading_seconds_left()
        if voice_wait is not None:
            if command in ("listen_to_conversation", "radiant_conversation", "ambient_bark"):
                return json.dumps({"status": "skipped", "reason": "voice_loading"})
            print(f"[AI CORE HUB] '{command or request_data.get('mode') or 'dialogue'}' turned away: NPC voices still loading (~{voice_wait}s).")
            return json.dumps(_voice_loading_response(voice_wait))

    if command == "listen_to_conversation":
        return handle_listen_to_conversation(api_key, model_name, world_id, request_data)

    if command == "radiant_conversation":
        return handle_listen_to_conversation(api_key, model_name, world_id, request_data, is_radiant=True)

    if command == "ambient_bark":
        return handle_ambient_bark(api_key, model_name, world_id, request_data)

    if request_data.get("mode") in ["player_speak", "player_thoughts"] or command in ["player_speak", "player_thoughts"]:
        return handle_player_speak(api_key, model_name, world_id, request_data, custom_sys_prompt)
        
    prompt = request_data.get("prompt", "")
    raw_npc_name = request_data.get("npc", "Narrator")
    raw_npc_id = request_data.get("npc_id", "Narrator")
    entity_type = request_data.get("entity_type", "NPC")
    receipt = _trade_receipt(request_data.get("trade_receipt"), raw_npc_id)
    if request_data.get("trade_receipt") is not None and receipt is None:
        return json.dumps({"status": "error", "done": True, "error": "Invalid trade receipt.", "commands": [], "actions": []})
    if receipt:
        prompt = "[TRADE RECEIPT] " + receipt[0]
    is_narrator = (raw_npc_id or "").strip().lower() == "narrator"

    target_data_init = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else {}
    target_instance_id = str(request_data.get("instance_id") or target_data_init.get("instance_id") or "").strip()
    # CREATURE_SPEECH: a creature that may not talk gets a short notice instead of an AI reply.
    if not is_narrator and not gameplay.creature_can_talk(
        entity_type=entity_type,
        record_id=raw_npc_id,
        name=raw_npc_name,
        creature_type=str(target_data_init.get("creature_type") or ""),
    ):
        from sentient_core import name_generator as _ng
        shown_name = _ng.strip_instance_number(str(raw_npc_name or "")) or "It"
        return json.dumps({
            "done": True,
            "status": "muted",
            "reply": "",
            "notice": f"{shown_name} can't talk.",
            "muted_actor_id": raw_npc_id,
            "commands": [],
            "actions": [],
        })
    if is_narrator:
        npc_id, npc_name = raw_npc_id, raw_npc_name
    else:
        npc_id, npc_name = _resolve_actor_identity(
            world_id,
            raw_npc_id,
            raw_npc_name,
            race=str(target_data_init.get("race") or ""),
            gender=str(target_data_init.get("gender") or ""),
            role=str(target_data_init.get("class") or entity_type or "citizen"),
            entity_type=entity_type,
            instance_id=target_instance_id,
        )
        # Direct 1-on-1 conversation counts as a recent player sighting in this cell
        if request_data.get("los_to_player") is not False and request_data.get("detected_player") is not False:
            p_data_sig = request_data.get("player_data") if isinstance(request_data.get("player_data"), dict) else {}
            sig_cell = str(request_data.get("active_cell") or p_data_sig.get("cell") or target_data_init.get("cell") or "").strip()
            record_player_sighting(
                world_id,
                npc_id,
                sig_cell,
                player_name=str(p_data_sig.get("name") or ""),
                player_race=str(p_data_sig.get("race") or ""),
                npc_name=npc_name,
            )
    
    npc_mem = load_memory(world_id, npc_id)
    narrator_mem = load_memory(world_id, "Narrator")
    action_log = load_action_log(world_id)
    quest_log = load_quest_log(world_id)
    player_text = None
    if not is_narrator:
        action_log = {**action_log, "short_term": [entry for entry in action_log.get("short_term") or []
                      if not re.search(r"\btraveled from .+ to .+", str(entry), re.I)]}
    if not is_narrator:
        if prompt.startswith("Speak a short"):
            p_data_raw = request_data.get("player_data") or {}
            p_name = p_data_raw.get("name") or "You"
            p_race = _race_or_missing(p_data_raw.get("race"), "p_data_raw line5937")
            p_gender = _field_or_missing(p_data_raw.get("gender"), "gender", "p_data_raw line5948")
            p_class = p_data_raw.get("class") or "Adventurer"
            active_cell = p_data_raw.get("cell") or request_data.get("active_cell") or "Vvardenfell"

            target_data_raw = request_data.get("target_data") or {}
            t_race = target_data_raw.get("race") or ""
            t_class = target_data_raw.get("class") or ""
            target_desc = f"{t_race} {t_class}".strip() or "local"

            # 1. Immediate visible surroundings (items, containers, doors, nearby actors)
            nearby_list = request_data.get("nearby_entities") or []
            surroundings_items = []
            for ent in nearby_list[:25]:
                ent_name = ent.get("name") or ent.get("id") or ""
                ent_type = ent.get("type") or ""
                ent_dist = ent.get("distance", 999)
                if not ent_name or ent_name.lower() in [p_name.lower(), npc_name.lower(), "player"]:
                    continue
                if any(k in ent_type for k in ["NPC", "Creature", "Container", "Door", "Item", "Weapon", "Armor", "Static"]):
                    surroundings_items.append(f"{ent_name} ({ent_type}, ~{ent_dist} units)")
            surroundings_str = "; ".join(surroundings_items[:8]) if surroundings_items else "Open, quiet surroundings"

            # 2. Extract recent conversation context between player and this NPC
            recent_turns = []
            for m in npc_mem.get("short_term", [])[-6:]:
                role = m.get("role", "")
                text = (m.get("text") or "").strip()
                if not text or text.startswith("Speak a short") or text.startswith("Deliver an in-character"):
                    continue
                text = re.sub(r'\[SYSTEM INSTRUCTION:[^\]]+\]', '', text).strip()
                speaker = p_name if role == "user" else npc_name
                recent_turns.append(f"{speaker}: \"{text}\"")
            dialogue_history_str = "\n".join(recent_turns) if recent_turns else "None (just initiated dialogue)."

            # 3. Last thing NPC said
            last_npc_said = None
            for m in reversed(npc_mem.get("short_term", [])):
                if m.get("role") == "model":
                    last_npc_said = (m.get("text") or "").strip()
                    break

            last_npc_cue = f'\n- {npc_name} just said to you: "{last_npc_said}". Respond naturally to this!' if last_npc_said else f"\n- Initiate the discussion with {npc_name} naturally based on your location and situation."

            player_gen_prompt = f"""You are {p_name} ({p_race} {p_gender} {p_class}), an adventurer in Morrowind.
Current Location: {active_cell}
Speaking Directly To: {npc_name} ({target_desc})
Immediate Surroundings: {surroundings_str}

### Recent Conversation with {npc_name}:
{dialogue_history_str}
{last_npc_cue}

### DIRECTIVES:
- Speak 1 short, natural, in-character sentence directly to {npc_name}.
- React directly to what was just said or reference your immediate surroundings in {active_cell}.
- DO NOT repeat phrases, questions, or greetings you or {npc_name} already said earlier.
- DO NOT output internal thoughts, internal monologue, or thinking tags!
- DO NOT output quotes, asterisks, sound effects, or speaker labels. Output ONLY the raw spoken words."""

            player_spoken_reply = call_gemini_api(api_key, model_name, player_gen_prompt, [], max_tokens=75)
            player_spoken_reply = clean_player_speech_text(clean_utf8_to_ansi(player_spoken_reply))
            if not player_spoken_reply:
                player_spoken_reply = f"What do you make of this place, {npc_name}?"
            player_text = player_spoken_reply
            prompt = player_text

        effective_prompt = prompt
        prompt_lower = prompt.strip().lower()
        short_mem = npc_mem.get("short_term", [])
        
        p_name, _, _, _, _ = load_player_status_from_env_json(world_id)
        if receipt:
            action_log["short_term"].append(receipt[0] + " (" + npc_name + ").")
            save_action_log(world_id, action_log)
        elif prompt_lower.startswith("the player handed over "):
            item_details = prompt.replace("The player handed over ", "").replace(" to you.", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player just handed over {item_details}. React naturally in character based on your personality and current disposition (at 50+ be warm and appreciative; otherwise guarded or casual)—acknowledge what was given organically without over-apologizing or fawning.]"
            action_log["short_term"].append(f"{p_name} handed over {item_details} to {npc_name}.")
            save_action_log(world_id, action_log)
        elif "refused to give" in prompt_lower or "refused the request" in prompt_lower:
            item_details = prompt.replace("The player refused to give you ", "").replace(".", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player just refused to give you {item_details}! Express disappointment, frustration, or sadness in alignment with your personality, reacting directly to their refusal in your spoken dialogue.]"
            action_log["short_term"].append(f"{p_name} refused to give {item_details} to {npc_name}.")
            save_action_log(world_id, action_log)
        elif "accepted " in prompt_lower:
            item_details = prompt.replace("The player accepted ", "").replace(" from you.", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player ALREADY accepted and received {item_details}! You MUST NOT append any '[GIVE_ITEM: ...]' tag again! Simply express pleasure, warmth, or satisfaction in spoken dialogue without attaching any item tags!]"
            action_log["short_term"].append(f"{npc_name} gave {item_details} to {p_name}.")
            save_action_log(world_id, action_log)
        elif "declined " in prompt_lower:
            item_details = prompt.replace("The player declined ", "").replace(" offered by you.", "").strip()
            effective_prompt = f"{prompt} [SYSTEM INSTRUCTION: The player just declined {item_details}! Express surprise, polite acceptance, or mild disappointment in your spoken dialogue without attaching any item tags.]"
            action_log["short_term"].append(f"{p_name} declined {item_details} offered by {npc_name}.")
            save_action_log(world_id, action_log)
        elif prompt_lower in ["greet the player.", "greet the player"]:
            def is_valid_player_chat(m):
                if m.get("role") != "user":
                    return False
                t = (m.get("text") or "").strip()
                t_lower = t.lower()
                if not t:
                    return False
                if t_lower in ["voice", "greeting", "dialogue", "greet the player.", "greet the player"]:
                    return False
                if t.startswith("[Overheard") or t.startswith("Overheard"):
                    return False
                if t.startswith("Speak a short") or t.startswith("Describe what you observe"):
                    return False
                return True

            real_user_msgs = [m for m in short_mem if is_valid_player_chat(m)]
            if len(real_user_msgs) > 0:
                last_user_msg = real_user_msgs[-1].get("text", "").lower()
                if any(w in last_user_msg for w in ["goodbye", "farewell", "bye", "see you", "leaving"]):
                    effective_prompt = "The player previously said goodbye and has now returned shortly after to speak with you again. Deliver a natural re-engagement greeting acknowledging seeing them again so soon (e.g. 'Back so soon?', 'Did you forget to ask me something, sera?', 'Ah, you're back—what else is on your mind?'). Do NOT give a cold, first-time stranger intro!"
                else:
                    effective_prompt = "The player briefly stepped away or closed the dialogue window while you were speaking, and has now returned to talk with you again. Acknowledge their return naturally or ask what they need."
            else:
                eavesdrop_msgs = [m for m in short_mem if "overheard discussion" in str(m.get("text", "")).lower()]
                if eavesdrop_msgs:
                    effective_prompt = "The player has approached you directly right after you finished speaking with others nearby. Greet them naturally, transitioning smoothly from your previous conversation (e.g. 'Now then, sera, what can I do for you?', or 'Forgive me, I was just finishing up a word—what's on your mind?')."
                else:
                    effective_prompt = "Deliver an in-character initial greeting to the player character who has approached you. Introduce yourself or greet them naturally based on your disposition, race, faction, and location. Do NOT act like you already had an ongoing conversation with them."
        npc_mem["short_term"].append({"role": "user", "text": effective_prompt})
        handle_compression(api_key, model_name, world_id, npc_name, npc_mem, False)
    
    # NPC Mind now supplies an authored identity; do not layer an invented legacy bio over it.
    pers_summary, pers_goals = (None, None) if command == "dialogue" and not is_narrator else get_or_create_personality(
        api_key, model_name, world_id, npc_id, npc_name, entity_type)
    configs = prompt_generator.load_customization_files()
    knowledge_lines = _turn_knowledge_lines(world_id, prompt, narrator_mem, npc_mem, npc_id)

    # Detect repeating anchor words across recent turns to debounce loops (E7)
    forbidden_words = []
    if npc_mem.get("short_term"):
        recent_text = " ".join([m.get("text", "").lower() for m in npc_mem["short_term"][-4:] if isinstance(m, dict)])
        candidate_words = ["mud", "boots", "damp", "swamp", "linens", "mildew", "shoes", "ruined", "sewer", "socks", "wet", "rain"]
        for cw in candidate_words:
            if recent_text.count(cw) >= 2:
                forbidden_words.append(cw)

    if is_narrator:
        dm_state = load_dm_state(world_id)
        try:
            player_status = load_player_status_from_env_json(world_id)
        except Exception:
            player_status = ("the player", "outlander", "adventurer", "none", "none")
        dm_prompt, dm_title = prompt_generator.get_dynamic_dm_prompt(world_id, dm_state, player_status, configs)
        sys_prompt_lines = [dialogue_context.build_scene_description_prompt(
            dm_prompt=dm_prompt,
            custom_sys_prompt=custom_sys_prompt,
            env_context=format_environment_context(world_id),
            action_log=action_log,
            quest_log=quest_log,
            configs=configs,
        )] + knowledge_lines
        final_sys_prompt = "\n".join(sys_prompt_lines)
        narrator_mem["short_term"].append({"role": "user", "text": prompt + "\nDo NOT repeat previous scene descriptions. Focus on new ambient sights, sounds, wildlife, or subtle NPC movements."})
        prompt_generator.write_prompt_logic_info(world_id, final_sys_prompt, narrator_mem["short_term"], prompt)
        
        reply = call_gemini_api(api_key, model_name, final_sys_prompt, narrator_mem["short_term"])
        reply = clean_utf8_to_ansi(reply)
        
        if not reply:
            reply = "*(The wind shifts through Seyda Neen silently.)*"
            
        clean_reply = reply.strip()
        console.feed(f"Scene: {clean_reply}")
        narrator_mem["short_term"].append({"role": "model", "text": clean_reply})
        handle_compression(api_key, model_name, world_id, "Narrator", narrator_mem, True)
        save_memory(world_id, "Narrator", narrator_mem)
        
        try:
            quest_log = load_quest_log(world_id)
            quest_log["short_term"].append(f"Journal: Scene Description: {clean_reply}")
            compress_quest_log(api_key, model_name, world_id, quest_log)
            save_quest_log(world_id, quest_log)
            print(f"[AI CORE JOURNAL] Logged manual scene description to Quest Journal: {clean_reply}")
        except Exception as ex:
            print(f"[AI CORE ERROR] Failed to log manual scene description to Quest Journal: {ex}")
            
        return json.dumps({
            "done": True,
            "reply": clean_reply,
            "display_name": "Scene",
            "subtitle": {"speaker": "Scene", "text": clean_reply},
        })
    else:
        # A conversation keeps one fixed system prompt, so each request extends the previous
        # one and a local model server reuses its cache (sentient_core.conversation). What
        # changes during it travels in the turn message (sentient_core.dialogue_context).
        history = npc_mem.get("short_term") or [{"role": "user", "text": prompt}]
        latest = history[-1]
        latest_text = latest.get("text", "") if isinstance(latest, dict) else str(latest)
        speaker = dialogue_context.Speaker(
            npc_id=str(npc_id),
            name=npc_name,
            is_creature=str(entity_type).strip().lower() == "creature",
            personality=(pers_summary or "", pers_goals or ""),
            canon=prompt_generator.get_canonical_npc_lore(str(raw_npc_id or "").split("#", 1)[0], raw_npc_name),
        )
        _system_turn_prefixes = (
            "deliver an in-character initial greeting",
            "the player previously said goodbye",
            "the player briefly stepped away",
            "the player has approached you directly right after",
        )
        recent_spoken = tuple(
            str(m.get("text", ""))
            for m in history[-5:-1]
            if isinstance(m, dict)
            and not str(m.get("text", "")).strip().lower().startswith(_system_turn_prefixes)
        )
        _npc_mind_bind(api_key, model_name)  # npc-engine
        turn = dialogue_context.Turn(
            text=prompt,
            greeting=prompt.strip().lower() in ("greet the player.", "greet the player"),
            recent=recent_spoken,
        )
        observation = _dialogue_observation(request_data)
        session_key = (world_id, str(npc_id))
        session_signature = conversation_signature(npc_id, request_data)
        session = _conversations.resume(session_key, session_signature, fingerprint(history[:-1]))
        new_conversation = session is None
        if new_conversation:
            dm_notes_block = dm_director.build_dm_direction(
                world_id,
                str(npc_id),
                speaker.name,
                observation,
                is_creature=speaker.is_creature,
            )
            context = dialogue_context.start_context(
                speaker,
                observation,
                npc_mem,
                action_log,
                quest_log,
                configs,
                turn,
                custom_sys_prompt,
                dm_direction=dm_notes_block,
            )
            session = _conversations.start(
                session_key, session_signature, context.system_prompt, knowledge_lines, context=context
            )
            earlier, updates, lookups = (dialogue_context.conversation_messages(history[:-1]),
                                         dialogue_context.actor_turn_evidence(speaker, observation, turn),
                                         knowledge_lines)
        else:
            earlier = session.messages
            updates = dialogue_context.continue_context(
                session.context, speaker, observation, npc_mem, action_log, configs, turn
            )
            lookups = _conversations.take_new_knowledge(session, knowledge_lines)
        final_sys_prompt = session.system_prompt
        lesson_note = ""
        if command == "dialogue" and not turn.greeting and not speaker.is_creature:
            teacher = observation.get("target") or {}
            canon = speaker.canon or {}
            role = " ".join(str(value or "") for value in (
                speaker.name, teacher.get("class"), canon.get("class"), canon.get("occupation"), canon.get("services"),
            ))
            lesson_note = lesson_turn(
                (str(world_id), str(npc_id)), turn.text, role,
                available=not bool(request_data.get("in_combat") or target_data_init.get("in_combat")
                                   or target_data_init.get("hostile")),
            )
        stop = _dialogue_interrupts.stopped
        feature_notes, feature_cue, invited, journal_place, feature_action = [], "", None, "", None
        if command == "dialogue" and not speaker.is_creature and not turn.greeting:
            feature_notes, feature_cue, invited, journal_place, feature_action = _feature_turn(
                request_data, observation, npc_id, speaker, npc_mem, turn.text,
            )
        grounded_reply = None
        if command == "dialogue" and not speaker.is_creature and not turn.greeting and not stop():
            try:
                grounded_reply = _grounded_service_reply(world_id, npc_id, raw_npc_id, speaker.name,
                                                        turn.text, request_data, target_data_init)
            except (OSError, sqlite3.Error, _world.we.WorldEngineError) as exc:
                print(f"[GROUNDED SERVICE] could not resolve turn for {npc_id}: {exc}")
        if receipt:
            grounded_reply = receipt[1]
        elif command == "dialogue" and not speaker.is_creature and not turn.greeting and not grounded_reply and not lesson_note and not feature_cue and not stop():
            grounded_reply = _grounded_observation_reply(turn.text, request_data, history[:-1])
        if command == "dialogue" and not speaker.is_creature and not turn.greeting and not grounded_reply and not lesson_note and not feature_cue and not stop():
            try:
                active_cell = str(request_data.get("active_cell") or (request_data.get("player_data") or {}).get("cell") or "")
                authored = _world.engine().adapter.public_actor_topic_answer(raw_npc_id, turn.text, active_cell=active_cell)
                if authored:
                    grounded_reply = authored["text"]
                    print(f"[AUTHORED NPC TOPIC] {authored['edid']} {authored['topic']} {authored['plugin']} INFO {authored['info_id']} (speech only)")
            except (OSError, sqlite3.Error, _world.we.WorldEngineError) as exc:
                print(f"[AUTHORED NPC TOPIC] Could not resolve exact authored topic for {npc_id}: {exc}")
        if command == "dialogue" and not speaker.is_creature and not turn.greeting and not grounded_reply and not lesson_note and not feature_cue and not stop():
            try:
                active_cell = str(request_data.get("active_cell") or (request_data.get("player_data") or {}).get("cell") or "")
                grounded_reply = _grounded_actor_identity_reply(_world.engine().adapter, raw_npc_id, speaker.name, turn.text, active_cell)
                if grounded_reply:
                    print(f"[AUTHORED NPC PROFILE] {raw_npc_id}: deterministic role/services reply")
            except (OSError, sqlite3.Error, _world.we.WorldEngineError) as exc:
                print(f"[AUTHORED NPC PROFILE] Could not resolve {npc_id}: {exc}")
        guided_turn = bool(lesson_note or feature_cue or grounded_reply)
        if grounded_reply:
            feature_action = None
        turn_notes = updates + lookups + feature_notes + ([lesson_note] if lesson_note else [])
        if command == "dialogue" and not speaker.is_creature and not guided_turn:
            courtship = _optional_roleplay_cue(p_name, speaker.name, target_data_init, speaker.canon, turn.text)
            if courtship:
                turn_notes.append(courtship)
        if command == "dialogue" and not speaker.is_creature:
            eng = _world.engine()
            with eng._lock:
                witnessed = eng.recent_room_visits(eng.world(world_id), _world.we.pid(speaker.name))
            if witnessed:
                turn_notes.append("Your own witnessed arrivals (not public reports): " + " / ".join(witnessed))
            subject = turn.text.casefold()
            role_question = (not turn.greeting and not guided_turn and
                             bool(re.search(r"\b(?:role|occupation|good guard|business|barter|credit|trade|trader|advice|job|background|knight)\b", subject)))
            if role_question:
                try:
                    cards = _actor_public_evidence(eng.adapter, raw_npc_id, speaker.name, turn.text)
                    if cards:
                        turn_notes.extend(cards)
                    turn_notes.append("Answer the ordinary question with one or two concise natural spoken sentences. "
                                      "Use your own established public speech and class evidence, not a newly invented duty, "
                                      "service, possession, event, policy or personal history. Do not misstate or narrow a recorded service. "
                                      "When no specific fact is known, give an honest modest opinion or uncertainty.")
                except (OSError,sqlite3.Error,_world.we.WorldEngineError) as exc:
                    print(f"[NPC EVIDENCE] Cannot resolve exact public actor evidence: {exc}")
            place_now = str(request_data.get("active_cell") or (request_data.get("player_data") or {}).get("cell") or "").strip()
            if not turn.greeting:
                try:
                    named_places = eng.adapter.public_places_mentioned(turn.text)
                    if named_places:
                        cards_by_place = eng.adapter.public_place_records(named_places, limit=3)
                        cards = [cards_by_place[p.casefold()] for p in named_places if p.casefold() in cards_by_place]
                        if cards:
                            turn_notes.append("Public game knowledge relevant to the places the player named (not personal memory, "
                                              "live news, quest progress, or proof of a visit). Answer from these records or say you "
                                              "don't know; do not claim anyone traveled there or that a new event happened here. "
                                              + " / ".join(f"{card['place']} ({card['source']}): {card['fact']}" for card in cards))
                except (OSError, sqlite3.Error, _world.we.WorldEngineError) as exc:
                    print(f"[NPC LORE] Cannot resolve public game places for {npc_id}: {exc}")
            if not turn.greeting and re.search(r"\b(state|castle|estate|house|room|hall|cellar|chapel|kitchen|who lives|what is|what's|report|secret)\b", subject):
                try:
                    record = eng.adapter.record_profile(str(raw_npc_id or "").split("#",1)[0])
                    if record:
                        cards = eng.adapter.property_brief(place_now, record[0], turn.text)
                        if cards:
                            turn_notes.append("Established local layout and placed features this resident could describe: "
                                              "these are plugin records, not proof of current inventory or occupants. "
                                              "Missing facts remain unknown. " + " ".join(cards))
                        if re.search(r"\b(secret|hidden|concealed|passage)\b", subject):
                            role = str(speaker.name) + " " + str(record[1])
                            disposition = target_data_init.get("disposition")
                            if disposition is None and isinstance(target_data_init.get("stats"), dict):
                                disposition = target_data_init["stats"].get("disposition")
                            clue = eng.adapter.local_secret_lead(place_now, record[0], disposition, role)
                            turn_notes.append(clue or "No secret is established for you to reveal here. "
                                                      "You may decline or suggest a public source; never invent a passage.")
                        landmarks = eng.adapter.exterior_places(record[0]) if record[0] else ()
                        if landmarks:
                            turn_notes.append("Known vicinity from the map: " + ", ".join(landmarks) +
                                              ". This does not say you traveled there or know what has recently happened.")
                except (OSError, sqlite3.Error, _world.we.WorldEngineError) as exc:
                    print(f"[NPC LORE] Cannot load local records: {exc}")
        if command == "dialogue" and turn.text and not turn.greeting and not guided_turn:
            turn_notes.append(
                "Respond to the player's latest meaning first, in your own voice. Resolve short follow-ups "
                "from the previous exchange. Use current observations over earlier claims. If unsure, "
                "ask a specific question or admit uncertainty. Let your relationship shape the reply."
            )
            if re.search(r"\b(tell me about|what do you know|what(?:'s| is) the state|how (?:are|is) things|"
                         r"what happened|explain|give me (?:a |the )?report|report on|what can you tell me)\b",
                         turn.text, re.I):
                turn_notes.append(
                    "This asks for a substantive answer. When you have relevant established facts, give one coherent "
                    "reply of two to four sentences, roughly 35 to 75 words. Lead with the useful answer, then add "
                    "different relevant details or a next step. If you know little, reply briefly. Do not add filler "
                    "or invent events, possessions, or room details to reach a length."
                )
        turn_notes.append(f"You are {speaker.name}. Keep your actions, promises and possessions distinct from "
                          "the player's and other people's. A claim is not proof. Preserve established facts "
                          "unless something actually changed. You can disagree, joke or deliberately deceive.")
        turn_text = compose_turn_message(latest_text, turn_notes, forbidden_words)
        request_history = earlier + [{"role": "user", "text": turn_text}]
        print(
            f"[SENTIENT CONTEXT] npc={npc_id} conversation={'new' if new_conversation else 'continued'} "
            f"groups={','.join(sorted(session.context.groups)) or 'none'} "
            f"system_chars={len(final_sys_prompt)} turn_chars={len(turn_text)}"
        )
        prompt_generator.write_prompt_logic_info(world_id, final_sys_prompt, request_history, prompt)

        _feed_player_turn(request_data, prompt, speaker.name, turn.greeting)
        reply_started = time.perf_counter()

        voice_is_enabled = sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request_data.get("voice_enabled", True)
        target_data_stream = request_data.get("target_data") or {}
        if not isinstance(target_data_stream, dict) or not target_data_stream.get("race"):
            env_target = load_target_stats_from_env(world_id, npc_id) or {}
            if isinstance(env_target, dict):
                merged_td = dict(env_target)
                if isinstance(target_data_stream, dict):
                    merged_td.update({k: v for k, v in target_data_stream.items() if v})
                target_data_stream = merged_td
            else:
                target_data_stream = {}
        canon_info = speaker.canon if isinstance(getattr(speaker, "canon", None), dict) else {}
        stream_creature_type = str(target_data_stream.get("creature_type") or "").strip()
        stream_race = _infer_actor_race(
            raw_npc_id,
            raw_npc_name,
            target_data_stream.get("race") or canon_info.get("race") or "",
            entity_type,
            creature_type=stream_creature_type,
        )
        stream_gender = (
            "creature"
            if speaker.is_creature
            else (target_data_stream.get("gender") or canon_info.get("gender") or "m")
        )
        stream_creature_key = str(raw_npc_id or npc_id).split("#", 1)[0] if speaker.is_creature else None
        stream_req_id = str(request_data.get("request_id", ""))
        streamed_sentences = []

        def _on_dialogue_sentence(raw_sentence: str) -> None:
            if stop():
                return
            clean_s = clean_dialogue_text(raw_sentence, speaker.name, world_id)
            if not clean_s:
                return
            clean_s = _npc_mind_review(speaker, clean_s, prompt)  # npc-engine: second pass on each sentence
            if not clean_s:
                return
            if not is_narrator:
                clean_s = lore_check.validate(clean_s, speaker.name, world_id, request_data)
            if not clean_s:
                return
            idx = len(streamed_sentences)
            audio_file = None
            audio_duration = None
            if voice_is_enabled:
                try:
                    audio_file = sentient_voice.generate_npc_speech(
                        clean_s,
                        npc_name=speaker.name,
                        race=stream_race,
                        gender=stream_gender,
                        creature_key=stream_creature_key,
                        creature_type=stream_creature_type or None,
                        req_id=f"{stream_req_id}_s{idx}",
                    )
                    if audio_file:
                        dur = sentient_voice.get_audio_duration_seconds(audio_file)
                        if dur and dur > 0:
                            audio_duration = dur
                except Exception as v_err:
                    print(f"[AI VOICE WARNING] Streamed sentence {idx} TTS failed for '{speaker.name}': {v_err}")
            item = {"index": idx, "speaker": speaker.name, "text": clean_s}
            if audio_file:
                item["audio_file"] = audio_file
            if audio_duration:
                item["audio_duration"] = audio_duration
            streamed_sentences.append(item)
            mw_ipc.emit_stream_sentence(idx, speaker.name, clean_s, audio_file, audio_duration)

        on_sentence_cb = _on_dialogue_sentence if not guided_turn and LLM_CONFIG.get("provider") == "local" else None
        reply = grounded_reply or call_gemini_api(
            api_key,
            model_name,
            final_sys_prompt,
            request_history,
            max_tokens=350,
            fallback_model=None,
            on_sentence=on_sentence_cb,
            should_stop=stop,
            ide_dialogue=True,
            single_attempt=LLM_CONFIG.get("provider") in ("openrouter", "gemini"),
        )
        if stop():
            raise StreamStopped()
        if reply:
            mw_ipc.emit_status({"phase": "voicing"})
        reply = clean_utf8_to_ansi(reply)
        if not grounded_reply:
            reply = _npc_mind_finish(speaker, reply, streamed_sentences if on_sentence_cb else None, prompt)  # npc-engine
        
        lua_cmds = []
        requested_items = []
        offered_items = []
        if not reply:
            provider_name = LLM_CONFIG.get("provider", "local")
            if provider_name == "local":
                unavail_msg = "AI provider unavailable (start local model server on 127.0.0.1:1234). Your game state and memory remain safe."
            else:
                unavail_msg = "AI provider unavailable. Your game state and memory remain safe."
            console.feed(f"{unavail_msg} ({time.perf_counter() - reply_started:.1f} s)", "warn")
            return json.dumps({
                "done": True,
                "status": "provider_unavailable",
                "reply": unavail_msg,
                "display_name": "Sentient Morrowind",
                "subtitle": {"speaker": "Sentient Morrowind", "text": unavail_msg},
                "commands": [],
                "actions": [],
            })
        else:
            reply, lua_cmds, requested_items, offered_items = process_npc_action_tags(reply, npc_name)
            if guided_turn:
                lua_cmds, requested_items, offered_items = [], [], []
            # Resolve spell/faction/skill ids against the game's records and drop actions this
            # speaker cannot take, so the game never announces something that did not happen.
            speaker_info = request_data.get("target_data") if isinstance(request_data.get("target_data"), dict) else None
            lua_cmds, dropped_actions = actions.validate_engine_actions(lua_cmds, speaker_info)
            for why in dropped_actions:
                print(f"[AI CORE ACTION] Dropped for {npc_name}: {why}")
            reply = re.sub(r'\[\s*(?:GIVE|REQUEST)_ITEM\s*:\s*[^\]]+\]', '', reply, flags=re.IGNORECASE).strip()
            reply = clean_dialogue_text(reply, npc_name, world_id)

            if not is_narrator and on_sentence_cb is None and reply:
                reply = lore_check.validate(reply, npc_name, world_id, request_data)
        transaction = _trade_proposal(requested_items, offered_items, prompt, reply, request_data)
        if (requested_items or offered_items) and transaction is None:
            print("[TRADE] Rejected proposal: ambiguous direction, missing inventory, or no explicit exchange.")
        requested_items, offered_items = [], []
        if transaction:
            (requested_items if transaction["direction"] == "player_to_npc" else offered_items).append(transaction["item"])

        console.feed(f"{speaker.name}: {reply}  ({time.perf_counter() - reply_started:.1f} s)", "npc")
        for verb, items in (("asks for", requested_items), ("offers", offered_items)):
            if items:
                listed = ", ".join(f"{it.get('name') or it.get('id')} x{it.get('count', 1)}" for it in items)
                console.feed(f"{speaker.name} {verb} {listed}.", "quiet")

        companion_line = (
            _companion_comment(api_key, model_name, world_id, request_data, invited, speaker, prompt, reply, stop)
            if invited else None
        )
        if stop():
            raise StreamStopped()
        npc_mem["short_term"].append({"role": "model", "text": reply})
        save_memory(world_id, npc_id, npc_mem)
        _conversations.finish_turn(
            session_key, session, request_history, reply,
            fingerprint(load_memory(world_id, npc_id).get("short_term", [])),
        )
        
        display_name = speaker.name
        if feature_action:
            lua_cmds.append(feature_action)
        engine_actions = [cmd for cmd in lua_cmds if isinstance(cmd, dict) and cmd.get("action")]
        active_cell_live = (
            (request_data.get("player_data") or {}).get("cell")
            or request_data.get("active_cell")
            or ""
        )
        p_name_live = (request_data.get("player_data") or {}).get("name") or load_player_status_from_env_json(world_id)[0]
        # Deterministically record unforgettable permanent memories immediately (0 extra GPU tokens)
        perm_added = False
        mind = _npc_mind.mind()
        for fact in dm_director.extract_permanent_memories(
            player_name=p_name_live,
            npc_name=display_name,
            prompt_text=prompt,
            engine_actions=engine_actions,
            active_cell=active_cell_live,
        ):
            if dm_director.append_permanent_memory(npc_mem, fact):
                perm_added = True
                if mind:
                    _npc_mind.safe(mind.journal_note, "Conversation", display_name, active_cell_live, fact)
        if mind and lesson_note.startswith("The player's answer was"):
            _npc_mind.safe(mind.journal_note, "Lesson", display_name, journal_place, "Practiced a local trade with " + display_name + ".")
        if perm_added:
            save_memory(world_id, npc_id, npc_mem)

        for act_obj in engine_actions:
            act_kind = str(act_obj.get("action") or "").lower()
            if act_kind == "organic_quest":
                q_title = act_obj.get("title") or "Local Task"
                q_obj = act_obj.get("objective") or ("Speak with " + display_name)
                try:
                    persist_organic_quest_seed(
                        world_id,
                        {
                            "title": q_title,
                            "description": q_obj,
                            "giver_npc_id": str(npc_id),
                            "status": "offered",
                            "location": active_cell_live,
                            "stakes": q_obj,
                        },
                    )
                    from sentient_core.web_panel import ControlPanelBackend
                    ControlPanelBackend(os.getcwd()).create_organic_quest(
                        world_id,
                        {
                            "title": q_title,
                            "giver_entity_id": str(npc_id),
                            "objectives": [q_obj],
                            "location": active_cell_live,
                        },
                    )
                    dm_director.record_world_chronicle(world_id, f"{display_name} tasked {p_name_live} with '{q_title}'.", scope="local")
                except Exception as q_err:
                    print(f"[AI CORE QUEST WARNING] Could not persist organic quest: {q_err}")
            elif act_kind == "complete_quest":
                q_title = str(act_obj.get("title") or "").strip()
                if q_title:
                    dm_director.complete_organic_quest(world_id, q_title, completed_by=p_name_live)
                    ql_cur = load_quest_log(world_id)
                    j_done = f"Journal: Completed '{q_title}' for {display_name}."
                    if j_done not in ql_cur.get("short_term", []):
                        ql_cur.setdefault("short_term", []).append(j_done)
                        save_quest_log(world_id, ql_cur)
            elif act_kind == "crime":
                dm_director.record_world_chronicle(world_id, f"{display_name} reported {p_name_live} for a crime in {active_cell_live or 'town'}.", scope="local")
                dm_director.update_player_legend(world_id, deed=f"Reported for crime by {display_name}")
            elif act_kind == "ai_combat":
                dm_director.record_world_chronicle(world_id, f"{display_name} attacked {p_name_live} in {active_cell_live or 'town'}.", scope="local")
            elif act_kind == "faction_join":
                fac_id = str(act_obj.get("faction_id") or "").strip()
                if fac_id:
                    dm_director.record_world_chronicle(world_id, f"{p_name_live} joined {fac_id} through {display_name}.", scope="regional")
                    dm_director.update_player_legend(world_id, deed=f"Inducted into {fac_id}")
            elif act_kind == "faction_promote":
                fac_id = str(act_obj.get("faction_id") or "").strip()
                if fac_id:
                    dm_director.record_world_chronicle(world_id, f"{p_name_live} was promoted in {fac_id} by {display_name}.", scope="regional")
                    dm_director.update_player_legend(world_id, deed=f"Promoted in {fac_id}")

        res_dict = {
            "done": True,
            "reply": reply,
            "display_name": display_name,
            "subtitle": {"speaker": display_name, "text": reply},
            "commands": lua_cmds,
            "actions": engine_actions,
        }
        if streamed_sentences:
            res_dict["sentences"] = streamed_sentences
        if player_text:
            res_dict["player_text"] = player_text
        if transaction:
            res_dict["trade"] = transaction
            # Compatibility projection for OpenMW's existing offer UI.
            if requested_items:
                res_dict["requested_items"] = requested_items
            elif offered_items:
                res_dict["offered_items"] = offered_items

        # Voice Synthesis Hook (NPC and Player)
        voice_is_enabled = sentient_voice.VOICE_CONFIG.get("tts_enabled", False) and request_data.get("voice_enabled", True)
        p_clean = prompt.strip().lower()
        is_system_prompt = (
            is_narrator or
            p_clean == "" or
            p_clean in ["voice", "greeting", "dialogue", "greet the player.", "greet the player"] or
            p_clean.startswith("[") or
            p_clean.startswith("the player ") or
            p_clean.startswith("the player") or
            p_clean.startswith("player ") or
            p_clean.startswith("greet the player") or
            p_clean.startswith("describe what you observe") or
            p_clean.startswith("speak a short") or
            p_clean.startswith("deliver an in-character") or
            p_clean.startswith("witnessed ") or
            p_clean.startswith("overheard ")
        )
        is_player_spoken = not is_system_prompt

        if voice_is_enabled:
            # 1. Player Spoken Dialogue Voiceover (only for player_speak/auto-speak mode; not mic turns)
            try:
                is_player_speak_mode = str(request_data.get("mode") or "").strip().lower() == "player_speak"
                if is_player_spoken and is_player_speak_mode:
                    p_name, p_race, p_gender, _, _ = load_player_status_from_env_json(world_id)
                    clean_player_prompt = clean_dialogue_text(prompt, npc_name, world_id)
                    req_id_str = str(request_data.get("request_id", "req"))
                    p_audio_vfs = sentient_voice.generate_player_speech(clean_player_prompt, p_name, p_race, p_gender, f"p_{req_id_str}")
                    if p_audio_vfs:
                        res_dict["player_audio_file"] = p_audio_vfs
                        p_dur = sentient_voice.get_audio_duration_seconds(p_audio_vfs)
                        if p_dur and p_dur > 0:
                            res_dict["player_audio_duration"] = p_dur
                        print(f"[AI VOICE SUCCESS] Synthesized player 1-on-1 speech for '{p_name}' ({p_dur}s): {p_audio_vfs}")
            except Exception as pv_err:
                print(f"[AI VOICE WARNING] Player voice synthesis failed: {pv_err}")

            # 2. NPC Spoken Dialogue Voiceover (3D Positional on NPC)
            try:
                if not streamed_sentences and reply and reply != "..." and not is_narrator:
                    npc_race = stream_race
                    npc_gender = stream_gender
                    audio_vfs = sentient_voice.generate_npc_speech(
                        reply,
                        race=npc_race,
                        gender=npc_gender,
                        npc_name=npc_name,
                        creature_key=stream_creature_key,
                        creature_type=stream_creature_type or None,
                        req_id=str(request_data.get("request_id", "")),
                    )
                    if audio_vfs:
                        res_dict["audio_file"] = audio_vfs
                        audio_duration = sentient_voice.get_audio_duration_seconds(audio_vfs)
                        if audio_duration and audio_duration > 0:
                            res_dict["audio_duration"] = audio_duration
            except Exception as v_err:
                print(f"[AI VOICE WARNING] Voice synthesis failed for '{npc_name}': {v_err}")

        # Post-dialogue background compression & DM action logging
        # Running this asynchronously prevents blocking the player UI while compression prompts execute!
        def _bg_post_process():
            try:
                handle_compression(api_key, model_name, world_id, npc_name, npc_mem, False)
                save_memory(world_id, npc_id, npc_mem)
                
                p_name, _, _, _, _ = load_player_status_from_env_json(world_id)
                action_text = f"{p_name} spoke with {npc_name}, who said: \"{reply}\""
                action_log["short_term"].append(action_text)
                handle_action_compression(api_key, model_name, world_id, action_log, custom_sys_prompt)
                save_action_log(world_id, action_log)

                # 1. Proximity overhearing for nearby NPCs
                nearby_list = request_data.get("nearby_entities") or []
                active_cell = request_data.get("active_cell") or request_data.get("player_data", {}).get("cell") or "the area"
                clean_p = clean_dialogue_text(prompt, npc_name, world_id)
                clean_r = clean_dialogue_text(reply, npc_name, world_id)
                
                is_valid_speech = bool(clean_p and not is_system_prompt)
                if is_valid_speech:
                    overhear_dialogue = f"[Overheard {p_name} and {npc_name} speaking nearby in {active_cell}]:\n{p_name}: \"{clean_p}\"\n{npc_name}: \"{clean_r}\""
                elif "handed over" in clean_p.lower() or "accepted" in clean_p.lower():
                    overhear_dialogue = f"[Witnessed {p_name} and {npc_name} trading in {active_cell}]: {p_name} and {npc_name} exchanged items. {npc_name}: \"{clean_r}\""
                else:
                    overhear_dialogue = f"[Overheard {npc_name} speaking to {p_name} in {active_cell}]: \"{clean_r}\""

                distribute_proximity_overhearing(
                    world_id=world_id,
                    nearby_entities=nearby_list,
                    exclude_ids=[npc_id, npc_name],
                    dialogue_entry_text=overhear_dialogue,
                    max_dist=1200.0,
                    event_desc=f"{p_name} & {npc_name} 1-on-1 dialogue in {active_cell}"
                )

                # 2. Player character persistent memory
                if is_valid_speech:
                    save_player_dialogue_memory(world_id, p_name, "user", f"I spoke to {npc_name}: \"{clean_p}\"",
                                                api_key=api_key, model_name=model_name)
                save_player_dialogue_memory(world_id, p_name, "model", f"{npc_name} said: \"{clean_r}\"",
                                            api_key=api_key, model_name=model_name)
            except Exception as bg_err:
                print(f"[AI CORE ERROR] Background post-process failed: {bg_err}")
                

        if companion_line:
            first = {"speaker": display_name, "speaker_id": target_instance_id, "text": reply}
            for key in ("audio_file", "audio_duration"):
                if key in res_dict:
                    first[key] = res_dict[key]
            res_dict["sentences"] = [first, companion_line]
            console.feed(f"{companion_line['speaker']}: {companion_line['text']}", "npc")
        bg_executor.submit(_bg_post_process)

        return json.dumps(res_dict)


def start_ipc_services(api_key, model_name):
    """Bind the game IPC endpoints before any external model health check.

    The game must be able to reach the daemon while the provider is slow,
    unavailable, or being checked. Provider readiness is a request concern;
    it must never determine whether the local bridge is listening.
    """
    global should_shutdown, server_socket

    ready_path = os.path.join(os.getcwd(), "daemon_ready.json")
    try:
        # A supervisor must never accept readiness from an earlier daemon
        # session. The supervisor also validates the PID written below.
        if os.path.exists(ready_path):
            os.remove(ready_path)
    except Exception:
        pass

    server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server_socket.bind(("127.0.0.1", 50007))
    except OSError as exc:
        server_socket.close()
        print(f"[AI CORE STARTUP ERROR] Game IPC port 50007 unavailable; existing processes left running: {exc}")
        raise

    server_socket.listen(5)
    print("[AI CORE HUB] Python TCP Server Active. Listening on port 50007...")
    print("[AI CORE HUB] Press Ctrl+C at any time to stop the server.")

    try:
        _live_map()
    except Exception as map_err:
        print(f"[AI CORE WARNING] Could not start indexing the map: {map_err}")

    web_panel_url = ""
    try:
        # Refresh config/hotkeys.json + config/gameplay.json from .env so hand edits reach both engines.
        from sentient_core.web_panel import ControlPanelBackend
        ControlPanelBackend(root=os.getcwd()).sync_engine_config()
    except Exception as cfg_err:
        print(f"[AI CORE WARNING] Could not write engine config files: {cfg_err}")
    try:
        from sentient_core.web_panel import start_web_control_panel
        panel_port = int(read_setting("WEB_PANEL_PORT") or "50008")
        panel_srv = start_web_control_panel(root=os.getcwd(), port=panel_port)
        if panel_srv is not None:
            web_panel_url = panel_srv.url
            print(f"[AI CORE HUB] Web Control Panel Active at {web_panel_url}")
            console.feed(f"Control panel: {web_panel_url}", log=False)
    except Exception as panel_err:
        print(f"[AI CORE WARNING] Web Control Panel could not start: {panel_err}")

    try:
        ready_payload = {
            "pid": os.getpid(),
            "port": 50007,
            "web_panel_url": web_panel_url,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "contract": "sentient_morrowind.daemon_ready.v1",
        }
        ready_tmp = ready_path + ".tmp"
        with open(ready_tmp, "w", encoding="utf-8") as ready_file:
            json.dump(ready_payload, ready_file, ensure_ascii=False)
        os.replace(ready_tmp, ready_path)
    except Exception as ready_error:
        print(f"[AI CORE ERROR] Could not publish daemon readiness: {ready_error}")

    should_shutdown = False
    _shutdown_ref[0] = False
    mw_ipc.configure(
        shutdown_ref=_shutdown_ref,
        request_handler=process_request,
        extract_json_fn=extract_json_from_text,
        ingest_payload_fn=ingest_live_payload,
    )

    listener = threading.Thread(
        target=mw_ipc.socket_listener_thread,
        args=(api_key, model_name, server_socket),
        name="MWSE-TCP",
        daemon=True,
    )
    listener.start()

    if _GROUNDING_SELECTION is None:
        ipc_listener = threading.Thread(
            target=mw_ipc.file_ipc_watcher_thread,
            args=(api_key, model_name),
            name="OpenMW-IPC",
            daemon=True,
        )
        ipc_listener.start()

    if _GROUNDING_SELECTION is None or _GROUNDING_SELECTION.runtime=="openmw":
        # Dock the OpenMW "* Chat *" bar to the dialogue window saved in settings.cfg.
        try:
            mw_ipc.update_chat_layout()
        except Exception as layout_error:
            print(f"[AI CORE] Chat bar layout not updated: {layout_error}")

        log_listener = threading.Thread(
            target=mw_ipc.openmw_log_watcher_thread,
            args=(api_key, model_name),
            name="OpenMW-Log",
            daemon=True,
        )
        log_listener.start()


_LOCAL_LLM_PROCESS = None
_LOCAL_LLM_STARTED_AT = 0.0
_LOCAL_AUX_PROCESSES = []


def _is_local_port_open(host: str, port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _parse_local_host_port(url: str, default_port: int = 1234) -> tuple[str, int]:
    m = re.search(r"://([^/:]+)(?::(\d+))?", str(url or ""))
    if not m:
        return ("127.0.0.1", default_port)
    host = m.group(1) or "127.0.0.1"
    port = int(m.group(2)) if m.group(2) else default_port
    return (host, port)


def _resolve_local_llm_exe() -> str:
    configured = (read_setting("LOCAL_LLM_EXE") or "").strip()
    if configured and os.path.isfile(configured):
        return configured
    home = os.path.expanduser("~")
    preferred = os.path.join(
        home,
        r".lmstudio\extensions\backends\llama.cpp-win-x86_64-vulkan-avx2-2.21.0\llama-server.exe",
    )
    if os.path.isfile(preferred):
        return preferred
    backends_dir = os.path.join(home, ".lmstudio", "extensions", "backends")
    if os.path.isdir(backends_dir):
        candidates = []
        for entry in os.listdir(backends_dir):
            exe_path = os.path.join(backends_dir, entry, "llama-server.exe")
            if os.path.isfile(exe_path):
                is_vulkan = 1 if "vulkan" in entry.lower() else 0
                candidates.append((is_vulkan, entry, exe_path))
        if candidates:
            candidates.sort(reverse=True)
            return candidates[0][2]
    return ""


def _resolve_local_llm_gguf(model_alias: str = "google/gemma-4-e2b") -> str:
    configured = (read_setting("LOCAL_LLM_GGUF") or read_setting("LOCAL_LLM_MODEL_PATH") or "").strip()
    if configured and os.path.isfile(configured):
        return configured
    home = os.path.expanduser("~")
    preferred = os.path.join(
        home,
        r".lmstudio\models\lmstudio-community\gemma-4-E2B-it-GGUF\gemma-4-E2B-it-Q4_K_M.gguf",
    )
    if os.path.isfile(preferred) and ("gemma-4-e2b" in (model_alias or "").lower() or not model_alias):
        return preferred
    models_dir = os.path.join(home, ".lmstudio", "models")
    if os.path.isdir(models_dir):
        tokens = [t for t in re.split(r"[^a-z0-9]+", (model_alias or "google/gemma-4-e2b").rsplit("/", 1)[-1].lower()) if t]
        fallback_gguf = ""
        for root_dir, _, files in os.walk(models_dir):
            for fname in files:
                lower = fname.lower()
                if not lower.endswith(".gguf") or lower.startswith("mmproj"):
                    continue
                full = os.path.join(root_dir, fname)
                if not fallback_gguf:
                    fallback_gguf = full
                if all(tok in lower for tok in tokens):
                    return full
        return fallback_gguf
    return ""


def _find_aux_tool_dir(env_key: str, subdir_name: str) -> str:
    """Resolve optional local tool folders via .env override or portable relative tools/ lookup."""
    env_val = str(read_setting(env_key) or os.environ.get(env_key, "") or "").strip()
    if env_val and os.path.isdir(env_val):
        return env_val
    base_dir = os.environ["SENTIENT_GAME_ROOT"]
    for candidate in (
        os.path.join(base_dir, "tools", subdir_name),
        os.path.join(os.path.dirname(base_dir), "tools", subdir_name),
    ):
        if os.path.isdir(candidate):
            return candidate
    return ""


_WHISPER_LOCK = threading.Lock()
_WHISPER_PROCESS = None
_WHISPER_STARTED = float("-inf")


def _require_local_whisper(wait=True):
    """Preflight the bundled listener and restart only that exact backend if it died."""
    global _WHISPER_PROCESS, _WHISPER_STARTED
    import subprocess
    from urllib.parse import urlsplit
    if not sentient_voice.VOICE_CONFIG.get("mic_enabled", True):
        return False
    endpoint = urlsplit(sentient_voice.whisper_endpoint())
    if endpoint.scheme != "http" or endpoint.hostname not in ("127.0.0.1", "localhost") or endpoint.port != 8080:
        return False  # User-configured endpoint is not ours to manage.
    host = "127.0.0.1"
    if _is_local_port_open(host, 8080):
        return True
    with _WHISPER_LOCK:
        if _is_local_port_open(host, 8080):
            return True
        if _WHISPER_PROCESS is None or _WHISPER_PROCESS.poll() is not None:
            if _WHISPER_PROCESS is not None:
                print(f"[WHISPER SERVICE ERROR] process exited with code {_WHISPER_PROCESS.returncode}; "
                      "see whisper-server.log")
                if time.monotonic() - _WHISPER_STARTED < 12:
                    raise RuntimeError("Whisper exited shortly after launch; see whisper-server.log")
            directory = _find_aux_tool_dir("WHISPER_DIR", "whisper-gpu")
            exe = os.path.join(directory, "build-ninja", "bin", "whisper-server.exe")
            model = os.path.join(directory, "models", "ggml-large-v3-turbo-q8_0.bin")
            vad = os.path.join(directory, "models", "ggml-silero-v6.2.0.bin")
            if not directory or not os.path.isfile(exe) or not os.path.isfile(model):
                raise RuntimeError("Whisper binary or model missing; cannot start speech input")
            args = [exe, "-m", model, "--host", host, "--port", "8080",
                    "-dev", "0", "-l", "en", "-bs", "5", "-t", "4", "-sns"]
            if os.path.isfile(vad):
                args.extend(["--vad", "-vm", vad])
            with open(os.path.join(directory, "whisper-server.log"), "a", encoding="utf-8") as log:
                log.write(f"\n[Sentient] Starting Whisper {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
                log.flush()
                old_process = _WHISPER_PROCESS
                _WHISPER_PROCESS = subprocess.Popen(args, cwd=directory, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                _WHISPER_STARTED = time.monotonic()
                if old_process in _LOCAL_AUX_PROCESSES:
                    _LOCAL_AUX_PROCESSES.remove(old_process)
                _LOCAL_AUX_PROCESSES.append(_WHISPER_PROCESS)
            print(f"[WHISPER SERVICE] Started configured backend, PID {_WHISPER_PROCESS.pid}.")
        process = _WHISPER_PROCESS
    if not wait:
        return True
    until = _WHISPER_STARTED + 8
    while True:
        if _is_local_port_open(host, 8080):
            return True
        if process.poll() is not None:
            raise RuntimeError(f"Whisper exited with code {process.returncode}; see whisper-server.log")
        if time.monotonic() >= until:
            raise RuntimeError("Whisper did not open port 8080; see whisper-server.log")
        time.sleep(.15)


def autostart_local_services() -> bool:
    """Auto-start local llama-server (and optional Whisper/XTTS services) if configured and not yet running."""
    global _LOCAL_LLM_PROCESS, _LOCAL_LLM_STARTED_AT
    import subprocess
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    # 1. The same configured Whisper backend is supervised at startup and speech input.
    try:
        _require_local_whisper(wait=False)
    except (OSError, RuntimeError) as error:
        print(f"[AI CORE WARNING] Whisper startup: {error}")

    # 2. Local XTTS Voice Clone server (127.0.0.1:8021) when VOICE_OUTPUT_ENABLED=true
    # A fresh voice_status.json before the game starts: OpenMW only sees files that exist when it launches,
    # and a "loading" message left by the last session must not show again.
    _publish_voice_status("idle")
    try:
        if sentient_voice.VOICE_CONFIG.get("tts_enabled", True) and not _is_local_port_open("127.0.0.1", 8021):
            # The mod's own voice server (tools\voice-clone, set up once with setup_voice.py). Use the first
            # folder that is actually set up, so an unpacked-but-not-yet-set-up copy never hides a working one.
            clone_dir, clone_script, clone_py = "", "", ""
            base_dir = os.environ["SENTIENT_GAME_ROOT"]
            for cand in (
                str(read_setting("VOICE_CLONE_DIR") or "").strip(),
                os.path.join(base_dir, "tools", "voice-clone"),
                os.path.join(os.path.dirname(base_dir), "tools", "voice-clone"),
            ):
                if not cand:
                    continue
                c_script = os.path.join(cand, "clone_server.py")
                c_py = os.path.join(cand, "venv", "Scripts", "pythonw.exe")
                if os.path.isfile(c_script) and os.path.isfile(c_py):
                    clone_dir, clone_script, clone_py = cand, c_script, c_py
                    break
                if not clone_dir and os.path.isfile(c_script):
                    clone_dir = cand  # present but not set up yet: mentioned in the warning below
            # A standard xtts-api-server install: <XTTS_SERVER_DIR or C:\xtts>\venv + speakers\
            xtts_dir = (read_setting("XTTS_SERVER_DIR") or "").strip() or r"C:\xtts"
            xtts_py = ""
            for exe_name in ("pythonw.exe", "python.exe"):
                cand = os.path.join(xtts_dir, "venv", "Scripts", exe_name)
                if os.path.isfile(cand):
                    xtts_py = cand
                    break
            if clone_dir and os.path.isfile(clone_script) and os.path.isfile(clone_py):
                proc = subprocess.Popen(
                    [clone_py, "-B", clone_script],
                    cwd=os.path.dirname(clone_script),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=create_no_window,
                )
                _LOCAL_AUX_PROCESSES.append(proc)
                sentient_voice.note_voice_server_started()
                print("[AI CORE HUB] Auto-started XTTS voice clone server on 127.0.0.1:8021.")
                console.feed("NPC voices loading (about a minute); the game says when they are ready. "
                             "Hotkeys: [K] Talk  [V] Mic Toggle  [L] Listen  [O] Speak to NPCs", "quiet", log=False)
                threading.Thread(target=_announce_voice_ready, name="voice-ready", daemon=True).start()
            elif xtts_py:
                import shutil as _shutil
                device = (read_setting("XTTS_DEVICE") or "auto").strip().lower()
                if device not in ("cuda", "cpu"):
                    device = "cuda" if _shutil.which("nvidia-smi") else "cpu"
                speakers_dir = (read_setting("XTTS_SPEAKERS_DIR") or "").strip() or os.path.join(xtts_dir, "speakers")
                proc = subprocess.Popen(
                    [xtts_py, "-m", "xtts_api_server", "-p", "8021", "-d", device, "-sf", speakers_dir],
                    cwd=xtts_dir,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=create_no_window,
                )
                _LOCAL_AUX_PROCESSES.append(proc)
                print(f"[AI CORE HUB] Auto-started XTTS voice server ({device}) from {xtts_dir} on 127.0.0.1:8021.")
                console.feed(f"Voice server starting ({device}); NPC voices begin once it has loaded.", "quiet", log=False)
            elif clone_dir:
                print(f"[AI CORE WARNING] Voice server in {clone_dir} is not set up yet (no venv).")
                console.feed(
                    "Voice server not set up yet: run  python tools\\voice-clone\\setup_voice.py  once "
                    "(see the Player Guide: Setting up voices). Subtitles only until then.",
                    "warn",
                )
            else:
                print("[AI CORE WARNING] Voice output is on, but no XTTS voice server is installed or running on 127.0.0.1:8021.")
                console.feed(
                    "Voice output is on, but no voice server was found. NPCs will use subtitles only "
                    "(see the Player Guide: Setting up voices).",
                    "warn",
                )
    except Exception as c_err:
        print(f"[AI CORE WARNING] Voice clone autostart skipped: {c_err}")

    # 3. Local LLM server (llama-server.exe on 127.0.0.1:1234) when API_PROVIDER=local
    if os.environ.get("SENTIENT_MANAGE_LM_STUDIO") == "1":
        return False  # MO2 starts LM Studio while the daemon brings up the local voice services.
    if LLM_CONFIG.get("provider", "gemini") != "local":
        return False

    base_url = LLM_CONFIG.get("local_llm_url") or "http://127.0.0.1:1234/v1"
    host, port = _parse_local_host_port(base_url, 1234)
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    if _is_local_port_open(host, port):
        return True

    model_alias = LLM_CONFIG.get("local_llm_model") or "google/gemma-4-e2b"
    llama_exe = _resolve_local_llm_exe()
    model_gguf = _resolve_local_llm_gguf(model_alias)
    if not llama_exe or not model_gguf:
        print(f"[AI CORE WARNING] Could not auto-start local LLM: exe={llama_exe!r}, gguf={model_gguf!r}")
        return False

    try:
        log_path = os.path.join(os.path.dirname(llama_exe), "sentient-local-llm.log")
        try:
            log_handle = open(log_path, "w", encoding="utf-8")
        except OSError:
            log_handle = open(os.path.join(os.getcwd(), "local_llm_server.log"), "w", encoding="utf-8")

        llm_args = [
            llama_exe,
            "-m", model_gguf,
            "-dev", read_setting("LOCAL_LLM_DEVICE") or "Vulkan0",
            "-ngl", "all",
            "-c", read_setting("LOCAL_LLM_CTX") or "32768",
            "-fa", "on",
            "-np", "1",
            "--cache-ram", "2048",
            "-rea", "off",
            "--alias", model_alias,
            "--host", host,
            "--port", str(port),
        ]
        _LOCAL_LLM_PROCESS = subprocess.Popen(
            llm_args,
            cwd=os.path.dirname(llama_exe),
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            creationflags=create_no_window,
        )
        _LOCAL_LLM_STARTED_AT = time.monotonic()
        print(f"[AI CORE HUB] Auto-starting local model '{model_alias}' on {host}:{port} via {llama_exe}...")
        console.feed(f"Starting local model {model_alias} on GPU...", "quiet", log=False)
        return True
    except Exception as exc:
        print(f"[AI CORE WARNING] Failed to auto-start local model '{model_alias}': {exc}")
        return False


def wait_for_autostarted_local_llm(timeout: float = 25.0) -> bool:
    """If local llama-server was auto-started and is currently loading into VRAM, wait until it answers."""
    if _LOCAL_LLM_PROCESS is None or _LOCAL_LLM_PROCESS.poll() is not None:
        return False
    elapsed = time.monotonic() - _LOCAL_LLM_STARTED_AT
    if elapsed > 45.0:
        return False
    base = (LLM_CONFIG.get("local_llm_url") or "http://127.0.0.1:1234/v1").rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    deadline = time.monotonic() + max(1.0, min(timeout, 45.0 - elapsed))
    while time.monotonic() < deadline:
        if _LOCAL_LLM_PROCESS.poll() is not None:
            return False
        try:
            with urlopen_local(f"{base}/models", timeout=1.0) as response:
                response.read()
            return True
        except Exception:
            time.sleep(0.4)
    return False


def report_provider_status():
    """One startup line naming the active provider. For a local server it also checks,
    without generating anything, that the server answers."""
    provider = LLM_CONFIG.get("provider", "gemini")
    if provider != "local":
        print(f"[AI CORE HUB] Provider: {provider} (cloud).")
        console.feed(f"Model: {provider} (cloud).", log=False)
        return
    base = (LLM_CONFIG.get("local_llm_url") or "").rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    model = LLM_CONFIG.get("local_llm_model")
    try:
        with urlopen_local(f"{base}/models", timeout=2.0) as response:
            response.read()
        print(f"[AI CORE HUB] Provider: local model '{model}' at {base} (reachable).")
        console.feed(f"Model ready: {model} on this PC.", log=False)
    except Exception as exc:
        if _LOCAL_LLM_PROCESS is not None and _LOCAL_LLM_PROCESS.poll() is None:
            def _bg_wait_ready():
                if wait_for_autostarted_local_llm(timeout=30.0):
                    print(f"[AI CORE HUB] Provider: local model '{model}' at {base} (reachable).")
                    console.feed(f"Model ready: {model} on this PC.", log=False)
                else:
                    print(f"[AI CORE WARNING] Provider: auto-started local model '{model}' at {base} did not become ready in time.")
                    console.feed(f"Local model {model} failed to start; check local_llm_server.log.", "warn", log=False)
            threading.Thread(target=_bg_wait_ready, name="Local-LLM-Wait", daemon=True).start()
            return
        print(f"[AI CORE WARNING] Provider: local model '{model}' at {base} is NOT reachable ({exc}). "
              "Start the local server, or set API_PROVIDER=gemini in .env for cloud.")


def startup_model_check(api_key, model_name, fallback_model):
    """Run the optional provider smoke test without blocking game IPC."""
    print("[AI CORE HUB] Verifying AI model connection in background...")
    try:
        import random
        khajiit_dialogues = [
            ("Warm sands greet you, marsh-brother. Does this one find you well under this bitter sky?",
             "You are an Argonian wanderer in Morrowind speaking to your friendly Khajiit companion. Reply in character with your quiet, deliberate, and thoughtful Argonian voice (1 short sentence max)."),
            ("May your scales stay moist, friend. The Dunmer look upon us with cold eyes, but this one has sharp claws, yes?",
             "You are an Argonian in Morrowind speaking to a loyal Khajiit friend. Reply in character with calm, hissing Argonian wit and brotherhood (1 short sentence max)."),
            ("Bright moons shine upon us, marsh-kin. Has this one told you of the sweet moon sugar back in Elsweyr?",
             "You are an Argonian in Morrowind speaking to a friendly Khajiit merchant. Reply in character with dry, humorous Argonian perspective (1 short sentence max)."),
        ]
        khajiit_line, sys_instruct = random.choice(khajiit_dialogues)
        sample_reply = call_gemini_api(
            api_key,
            model_name,
            sys_instruct,
            [{"role": "user", "text": khajiit_line}],
            max_tokens=60,
            fallback_model=fallback_model,
        )
        if sample_reply:
            argonian_reply = sample_reply.strip()
            print(f"[AI CORE TEST] Khajiit: \"{khajiit_line}\"")
            print(f"[AI CORE TEST] Argonian: \"{argonian_reply}\"")
            try:
                if sentient_voice and hasattr(sentient_voice, "VOICE_CONFIG") and sentient_voice.VOICE_CONFIG.get("enabled"):
                    sentient_voice.generate_npc_voice(argonian_reply, npc_name="Argonian Wanderer", race="argonian", gender="m")
            except Exception:
                pass
        else:
            print("[AI CORE WARNING] Background sample generation returned an empty response. Provider readiness will be checked per request.")
    except Exception as sample_err:
        print(f"[AI CORE WARNING] Background sample generation failed: {sample_err}")


def main():
    global should_shutdown, server_socket
    heard_memory.start(
        get_world_dir,
        (str(v.get("name") or "") for v in prompt_generator.CANONICAL_NPC_LORE.values() if isinstance(v, dict)),
        name_of=lambda npc_id: str((prompt_generator.get_canonical_npc_lore(npc_id) or {}).get("name") or ""),
    )
    threading.Thread(
        target=heard_memory.cleanup_all,
        args=(os.path.dirname(os.path.abspath(get_world_dir("cleanup_probe"))),
              ['~/Documents/My Games/OpenMW/saves', '~/Documents/My Games/Morrowind/Saves', '%LOCALAPPDATA%/ModOrganizer/Morrowind/profiles']),
        name="MemoryCleanup", daemon=True,
    ).start()
    install_daemon_logging()
    try:
        lore_check.prepare_library(os.environ["SENTIENT_GAME_ROOT"], grounding=_GROUNDING_SELECTION)
    except Exception as exc:
        print(f"[AI CORE STARTUP ERROR] Required lore index: {exc}")
        raise
    _world_call("world engine start", _world_start)  # world-engine
    _morrowind_mind.start_library()
    disable_windows_quickedit()
    print("[AI CORE HUB] Python Daemon starting...")
    verbose = debug_enabled()
    if verbose:
        print("[AI CORE HUB] Verbose logging ON (SENTIENT_DEBUG=1).")
    else:
        print("[AI CORE HUB] Verbose logging off. Set SENTIENT_DEBUG=1 in .env for the banner, per-request IPC trace and provider self-test.")
    emblem = r"""
          /\_/\                                             /|___/\
         ( 'o' )       .-------------------------.         /  o O  \>
         >  ^  <      (    SENTIENT MORROWIND     )       (   ===   )
        /   ~   \      `-------------------------'        /  `---'  \
       / |     | \     "Warm sands, marsh-friend."       / /| ::: |\ \
      (_/  ---  \_)    "The Hist flows, warm-fur."      (_/ | === | \_)
        [Khajiit]                                         [Argonian]
    """
    if verbose:
        print(emblem)
    api_key, model_name, fallback_model, lightweight_model = parse_env()
    if not api_key:
        sys.exit(1)
        
    print(f"[AI CORE HUB] Loaded configuration: Primary={model_name}, Fallback={fallback_model}, Lightweight={lightweight_model}")
    
    # Ensure base OpenMW config directory exists
    os.makedirs(get_primary_config_dir(), exist_ok=True)

    try:
        pruned_logs = console.prune_oversized_logs()
        if pruned_logs:
            print(f"[AI CORE HEALTH] Pruned oversized logs: {', '.join(pruned_logs)}")
    except Exception as prune_err:
        print(f"[AI CORE HEALTH WARNING] Log cap check skipped: {prune_err}")
    
    print("[AI CORE DIAGNOSTIC] Verifying game environment and mod installation...")
    lua_dir = os.path.join("Data Files", "scripts", "sentient_morrowind")
    if os.path.exists(lua_dir):
        print(f"[AI CORE DIAGNOSTIC] OpenMW Lua scripts verified at: {os.path.abspath(lua_dir)}")
    else:
        print(f"[AI CORE WARNING] Could not find '{lua_dir}'! Make sure main.py is running directly inside your main Morrowind game directory.")
        
    omw_script = os.path.join("Data Files", "sentient_morrowind.omwscripts")
    if os.path.exists(omw_script):
        print(f"[AI CORE DIAGNOSTIC] Mod registration file verified: {omw_script}")
    else:
        print(f"[AI CORE WARNING] Missing '{omw_script}' in Data Files! OpenMW needs this file enabled to load Lua scripts.")
    
    # Auto-start local model server (and optional Whisper/XTTS servers) before game IPC starts,
    # so the GPU is already loading the GGUF while OpenMW/Morrowind boots.
    autostart_local_services()
    # Local IPC comes up immediately; external model checks cannot hold the
    # game at "connection refused" while DNS/API calls are slow or offline.
    try:
        start_ipc_services(api_key, model_name)
    except Exception:
        sys.exit(1)
    report_provider_status()

    # The provider self-test spends a real model call, so it only runs in verbose mode.
    if verbose:
        startup_check = threading.Thread(
            target=startup_model_check,
            args=(api_key, model_name, fallback_model),
            name="Provider-Startup-Check",
            daemon=True,
        )
        startup_check.start()
    
    if LLM_CONFIG.get("game_data_bios"):
        print("[AI CORE PREGEN] NPC bios use game records only (0 model requests).")
    else:
        pregen_listener = threading.Thread(target=batch_pregen_worker, args=(api_key, model_name, lightweight_model), daemon=True)
        pregen_listener.start()
    
    try:
        while not should_shutdown:
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n[AI CORE HUB] Ctrl+C detected. Shutting down...")
        should_shutdown = True
        _shutdown_ref[0] = True
        
    try:
        server_socket.close()
    except Exception:
        pass
        
    print("[AI CORE HUB] Python Daemon stopped.")

if __name__ == "__main__":
    main()
