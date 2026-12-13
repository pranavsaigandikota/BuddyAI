from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from buddy_context import normalize_snapshot, resolve_context


NOW = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)


def item(id, kind="terminal", text="TypeError: cannot read property of undefined", **kwargs):
    return {"id": id, "kind": kind, "text": text, "project": "uKnight", "source": id,
            "captured_at": (NOW - timedelta(seconds=2)).isoformat(), "revision": 1, **kwargs}


def resolve(request, items, memories=(), **kwargs):
    return resolve_context(request, {"project": "uKnight", "items": items}, memories, now=NOW, **kwargs)


def test_active_terminal_grounded_without_executing_an_action():
    result = resolve("Remind me to fix this tomorrow", [item("error", active=True), item("docs", "browser", "Postgres guide")])
    assert result["decision"] == "resolved"
    assert result["selected_ids"] == ["error"]
    assert result["evidence"][0]["source"] == "error"
    assert "action" not in result


def test_active_browser_grounded_for_generic_reminder():
    result = resolve("Remind me about this tomorrow", [item("old-terminal"), item("page", "browser", "https://example.org/docs", active=True)])
    assert result["selected_ids"] == ["page"]


def test_two_active_errors_require_one_question():
    result = resolve("Remind me to fix this tomorrow", [item("error-a", active=True), item("error-b", active=True)])
    assert result["decision"] == "clarify"
    assert result["selected_ids"] == []
    assert result["question"].count("?") == 1


def test_selected_span_wins_over_whole_terminal():
    result = resolve("Remind me about this tomorrow", [item("window", active=True), item("selected", "selection", "TypeError on line 7", selected=True)])
    assert result["selected_ids"] == ["selected"]


def test_unique_named_error_disambiguates():
    result = resolve("Remind me about the authentication error", [item("auth", text="authentication error", active=True), item("build", text="compilation error", active=True)])
    assert result["selected_ids"] == ["auth"]


def test_selected_context_cannot_cross_project_silently():
    result = resolve("Remind me about this tomorrow", [item("other", "selection", selected=True, project="OtherApp")])
    assert result["decision"] == "clarify"
    assert result["reason"] == "project_conflict"


def test_explicit_project_name_can_target_an_inactive_project():
    result = resolve("Remind me about the OtherApp error", [item("other", project="OtherApp"), item("current", active=True)])
    assert result["selected_ids"] == ["other"]


def test_stale_terminal_never_resolved_as_current():
    result = resolve("Remind me about this error", [item("old", captured_at=(NOW-timedelta(minutes=8)).isoformat())])
    assert result["decision"] == "clarify"
    assert result["reason"] == "stale_context"


def test_missing_timestamp_requires_verification():
    result = resolve("Remind me about this", [item("unknown", captured_at=None)])
    assert result["decision"] == "clarify"


def test_future_timestamp_is_not_treated_as_fresh():
    result = resolve("Remind me about this", [item("future", captured_at=(NOW+timedelta(hours=1)).isoformat())])
    assert result["decision"] == "clarify"


def test_explicit_physical_request_requires_camera_not_selected_code():
    result = resolve("Remind me about this thing I am holding", [item("code", "selection", selected=True)])
    assert result["decision"] == "unavailable"
    assert result["reason"] == "camera_unavailable"


def test_fresh_camera_description_resolves():
    result = resolve("Remind me about this thing I am holding", [item("frame", "camera", "A person is holding a blue notebook")])
    assert result["selected_ids"] == ["frame"]


def test_camera_description_expires_quickly():
    result = resolve("What am I holding?", [item("frame", "camera", "A blue notebook", captured_at=(NOW-timedelta(seconds=12)).isoformat())])
    assert result["decision"] == "unavailable"


def test_conversation_ablation_does_not_read_desktop():
    result = resolve("Remind me about this", [item("screen", active=True)], mode="conversation_only")
    assert result["decision"] == "unavailable"


def test_conversation_ablation_can_use_supplied_conversation():
    result = resolve("Remind me about this", [item("topic", "conversation", "We are fixing login redirect error")], mode="conversation_only")
    assert result["selected_ids"] == ["topic"]


def test_previous_session_uses_memory_and_current_window_does_not_replace_it():
    memory = item("saved-error", "memory", "We were debugging the uKnight authentication error", context_kind="terminal", captured_at=(NOW-timedelta(days=1)).isoformat())
    result = resolve("Show me what I was debugging yesterday", [item("new-error", active=True)], [memory])
    assert result["selected_ids"] == ["saved-error"]
    assert result["reason"] == "memory_recall"


def test_desktop_ablation_cannot_claim_current_error_is_previous_session():
    memory = item("saved-error", "memory", context_kind="terminal", captured_at=(NOW-timedelta(days=1)).isoformat())
    result = resolve("Show me what I was debugging yesterday", [item("new-error", active=True)], [memory], mode="desktop")
    assert result["decision"] == "unavailable"


def test_superseded_and_deleted_memories_are_not_recalled():
    result = resolve("Show me what I was debugging yesterday", [], [item("gone", "memory", deleted=True), item("outdated", "memory", superseded=True)])
    assert result["decision"] == "unavailable"


def test_newer_revision_wins_for_same_source():
    old = item("revision-one", "memory", source="uKnight/error", revision=1)
    new = item("revision-two", "memory", source="uKnight/error", revision=2)
    result = resolve("Show me what I was debugging yesterday", [], [old, new])
    assert result["selected_ids"] == ["revision-two"]


def test_fresh_desktop_has_priority_over_old_memory_for_current_reference():
    result = resolve("Remind me about this error", [item("current", active=True)], [item("saved", "memory", captured_at=(NOW-timedelta(days=1)).isoformat())])
    assert result["selected_ids"] == ["current"]


def test_request_snapshot_and_memories_are_not_mutated():
    snapshot = {"project":"uKnight", "items":[item("screen", active=True)]}
    memories = [item("saved", "memory")]
    original = deepcopy((snapshot,memories))
    resolve_context("Remind me about this", snapshot, memories, now=NOW)
    assert (snapshot,memories) == original


def test_normalization_ignores_invalid_items_and_accepts_conversation_history():
    result = normalize_snapshot({"items":[None, {"kind":"unknown","id":"x"}],"conversation":[{"role":"user","content":"We were fixing login."}]})
    assert len(result["items"]) == 1
    assert result["items"][0]["kind"] == "conversation"


def test_unknown_mode_is_rejected_instead_of_falling_back():
    with pytest.raises(ValueError): resolve("this", [], mode="something_else")
