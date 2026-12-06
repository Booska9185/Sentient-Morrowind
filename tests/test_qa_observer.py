from __future__ import annotations

from qa_observer.expected_messages import ExpectedMessageMemory
from qa_observer.report import build_report


def test_expected_messages_persist_and_match_only_the_selected_engine(tmp_path):
    path = tmp_path / "expected_messages.json"
    memory = ExpectedMessageMemory(path)
    saved = memory.remember(
        "Known texture warning from the legacy renderer",
        "Confirmed harmless on the MWSE launch path.",
        "mwse",
    )

    reloaded = ExpectedMessageMemory(path)
    match = reloaded.match("Warning: Known texture warning from the legacy renderer", "mwse")

    assert match and match["id"] == saved["id"]
    assert match["reason"] == "Confirmed harmless on the MWSE launch path."
    assert reloaded.match("Known texture warning from the legacy renderer", "openmw_0_52") is None


def test_expected_messages_reject_short_or_unexplained_patterns(tmp_path):
    memory = ExpectedMessageMemory(tmp_path / "expected_messages.json")

    try:
        memory.remember("Error", "This is expected.", "mwse")
    except ValueError as exc:
        assert "12 non-space characters" in str(exc)
    else:
        raise AssertionError("short patterns must not be accepted")

    try:
        memory.remember("A specific known warning message", "", "mwse")
    except ValueError as exc:
        assert "why this message is expected" in str(exc)
    else:
        raise AssertionError("messages require an explanation")


def test_report_separates_expected_messages_from_unmatched_errors():
    report = build_report([
        {"kind": "vision_observation", "status": "pass", "vision": {"phase": "error", "triage": {"status": "expected"}}},
        {"kind": "vision_observation", "status": "unknown", "vision": {"phase": "error", "triage": {"status": "review_required"}}},
    ])

    assert report["expected_message_matches"] == 1
    assert report["unmatched_errors_review_required"] == 1
    assert report["status"] == "not_release_ready"
