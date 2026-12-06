"""Conversation sessions keep each model request an exact extension of the previous one."""
from __future__ import annotations

from sentient_core.actions import is_protected_quest_item, process_npc_action_tags
from sentient_core.conversation import (
    ConversationSessions,
    compose_turn_message,
    conversation_signature,
    fingerprint,
)

KEY = ("world_a", "fargoth")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _request(distance: int = 200, inventory=None, cell: str = "Seyda Neen") -> dict:
    return {
        "player_data": {"cell": cell, "inventory": inventory or [{"id": "gold_001", "count": 5}]},
        "target_data": {"inventory": [], "distance": distance},
    }


def test_fingerprint_ignores_key_order() -> None:
    assert fingerprint({"a": 1, "b": [1, 2]}) == fingerprint({"b": [1, 2], "a": 1})


def test_signature_is_the_npc_and_the_cell() -> None:
    base = conversation_signature("fargoth", _request(distance=200))

    assert conversation_signature("fargoth", _request(distance=900)) == base
    assert conversation_signature("fargoth", _request(inventory=[{"id": "gold_001", "count": 4}])) == base
    assert conversation_signature("fargoth", _request(cell="Balmora")) != base
    assert conversation_signature("hrisskar", _request()) != base


def test_a_continuing_turn_extends_the_previous_request_exactly() -> None:
    sessions = ConversationSessions(clock=FakeClock())
    signature = conversation_signature("fargoth", _request())
    first = [{"role": "user", "text": "Hello."}]
    session = sessions.start(KEY, signature, "SYSTEM", [])
    sessions.finish_turn(KEY, session, first, "Greetings, outlander.", memory_fingerprint="fp-1")

    resumed = sessions.resume(KEY, signature, "fp-1")
    second = resumed.messages + [{"role": "user", "text": "Seen anyone suspicious?"}]

    assert resumed is session
    assert resumed.system_prompt == "SYSTEM"
    assert second[: len(first)] == first
    assert second[len(first)] == {"role": "model", "text": "Greetings, outlander."}


def test_changed_history_another_cell_or_long_pause_ends_the_session() -> None:
    clock = FakeClock()
    sessions = ConversationSessions(ttl_seconds=600, clock=clock)
    signature = conversation_signature("fargoth", _request())

    def live_session():
        session = sessions.start(KEY, signature, "SYSTEM", [])
        sessions.finish_turn(KEY, session, [{"role": "user", "text": "Hi"}], "Hello.", memory_fingerprint="fp")
        return session

    live_session()
    assert sessions.resume(KEY, signature, "fp-after-compression") is None
    assert sessions.resume(KEY, signature, "fp") is None  # ended, not merely skipped

    live_session()
    assert sessions.resume(KEY, conversation_signature("fargoth", _request(cell="Balmora")), "fp") is None

    live_session()
    clock.now += 601
    assert sessions.resume(KEY, signature, "fp") is None


def test_lookups_already_sent_are_not_repeated() -> None:
    sessions = ConversationSessions(clock=FakeClock())
    session = sessions.start(KEY, "sig", "SYSTEM", ["### Facts", "- Fargoth lost a ring.", ""])

    lines = sessions.take_new_knowledge(session, [
        "### Facts", "- Fargoth lost a ring.", "- Hrisskar collects taxes.", "",
        "### Lore", "- Fargoth lost a ring.", "",
    ])

    assert lines == ["### Facts", "- Hrisskar collects taxes.", ""]
    assert sessions.take_new_knowledge(session, ["### Facts", "- Hrisskar collects taxes.", ""]) == []


def test_turn_message_adds_context_only_when_there_is_some() -> None:
    assert compose_turn_message("Hello.", [], []) == "Hello."

    message = compose_turn_message("Hello.", ["### Facts", "- A fact.", ""], ["mud"])

    assert message.startswith("[Context for this turn]\n### Facts\n- A fact.")
    assert "repeated them recently: mud." in message
    assert message.endswith("\n\nHello.")


def test_process_npc_action_tags_extracts_items_and_actions_while_blocking_quest_items(capsys) -> None:
    assert is_protected_quest_item("wraithguard") is True
    assert is_protected_quest_item("bk_a1_1_caiuspackage") is True
    assert is_protected_quest_item("gold_001") is False

    raw_reply = (
        "Take these coins for your trouble, outlander, and bring me an iron dagger. "
        "[GIVE: 15 drakes] "
        "[OFFER_ITEM: wraithguard] "
        "[REQUEST_ITEM: iron_dagger, 2] "
        "[REQUEST: bk_a1_1_caiuspackage] "
        "[DISP: +10] "
        "[AI: FOLLOW]"
    )

    cleaned, actions, requested_items, offered_items = process_npc_action_tags(raw_reply, npc_name="Fargoth")

    assert cleaned == "Take these coins for your trouble, outlander, and bring me an iron dagger."
    assert offered_items == [{"id": "gold_001", "count": 15}]
    assert requested_items == [{"id": "iron_dagger", "count": 2}]
    assert actions == [
        {"action": "disposition", "value": 10},
        {"action": "ai_follow"},
    ]

    output = capsys.readouterr().out
    assert "[AI CORE SECURITY]" in output
    assert "wraithguard" in output
    assert "bk_a1_1_caiuspackage" in output
    assert "[AI CORE ACTION TAGS]" in output
