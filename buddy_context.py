"""Local, deterministic reference grounding with explicit provenance.

This resolver selects evidence, not actions. It has no desktop, model, network or
tool dependencies, so the same policy can be replayed by Voicebench. Scores are
transparent heuristics; they are not a trained reranker or calibrated confidence.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import re
from typing import Any

MODES = {"conversation_only", "desktop", "desktop_memory"}
KINDS = {"terminal", "browser", "selection", "camera", "conversation", "memory"}
_IGNORE = set("a an and are as at be before can could do fix for from get give have help i in is it me my of on please put remind save show that the then these this those to tomorrow was were what where with you yesterday".split())


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result.astimezone(timezone.utc)


def _tokens(value: str) -> set[str]:
    return set(re.findall(r"[\w.-]+", value.casefold())) - _IGNORE


def _actionable_history(text: str) -> bool:
    """Do not promote greetings, questions or project presence into referents."""
    text = text.strip()
    if text.endswith("?"):
        return False
    if re.fullmatch(r"(?:i am|i'm|we are|we're) (?:working|coding)(?: in| on)? .+[.!]?", text, re.I):
        return False
    concrete = re.search(r"https?://|\b(error|exception|traceback|bug|debugging|fixing|outfit|wearing|holding|article|document|certificate|deadline)\b", text, re.I)
    return bool(concrete or len(text.split()) >= 5)


def normalize_snapshot(snapshot: dict | None) -> dict:
    """Copy supported input fields without mutating the caller's snapshot."""
    if not isinstance(snapshot, dict):
        snapshot = {}
    result = {"project": str(snapshot.get("project") or ""), "items": [], "conversation": deepcopy(snapshot.get("conversation", []))}
    items = snapshot.get("items", [])
    if not isinstance(items, list):
        items = []
    for item in items:
        if not isinstance(item, dict) or item.get("kind") not in KINDS or not item.get("id"):
            continue
        normalized = deepcopy(item)
        normalized["id"] = str(item["id"])
        normalized["text"] = str(item.get("text") or item.get("summary") or "")[:24000]
        normalized["project"] = str(item.get("project") or "")
        result["items"].append(normalized)
    # Conversation history can supply evidence without any desktop permission.
    history = result["conversation"]
    if isinstance(history, str):
        history = [{"text": history}]
    if isinstance(history, list):
        for index, entry in enumerate(history):
            if not isinstance(entry, dict):
                continue
            text = entry.get("text", entry.get("content", ""))
            if not isinstance(text, str) or not text.strip() or not _actionable_history(text):
                continue
            result["items"].append({
                **deepcopy(entry), "id": str(entry.get("id", f"conversation-{index}")),
                "kind": "conversation", "text": text[:24000],
                "project": str(entry.get("project") or result["project"]),
                "source": entry.get("source", "conversation"),
            })
    return result


def _source_kind(item: dict) -> str:
    if item["kind"] != "selection":
        return item["kind"]
    source = item.get("source")
    declared = item.get("source_kind") or item.get("parent_kind")
    if not declared and isinstance(source, dict):
        declared = source.get("kind")
    if declared in ("terminal", "browser", "camera"):
        return declared
    text = item["text"].casefold()
    if re.search(r"traceback|exception|\berror\b|stack trace", text):
        return "terminal"
    if re.search(r"https?://|\bwebpage\b|\barticle\b", text):
        return "browser"
    return "selection"


def _route(request: str, snapshot: dict) -> str | None:
    text = request.casefold()
    if re.search(r"\b(holding|wearing|outfit|real life|physical world|look at me|see me|camera|in my hand)\b", text):
        return "camera"
    if re.search(r"\b(terminal|error|exception|traceback|stack trace|debugging|bug|compile|build failure)\b", text):
        return "terminal"
    if re.search(r"\b(browser|webpage|web page|website|article|tab|url)\b", text):
        return "browser"
    if re.search(r"\b(what goes with|match(?:es)? this|this outfit)\b", text):
        history = " ".join(item["text"] for item in snapshot["items"] if item["kind"] == "conversation").casefold()
        if re.search(r"\b(outfit|shirt|trousers|jacket|wearing|fashion)\b", history):
            return "camera"
        if re.search(r"\b(code|programming|function|variable|terminal)\b", history):
            return "terminal"
    return None


def _result(decision: str, reason: str, evidence: list[dict] | None = None,
            question: str | None = None, ranked_ids: list[str] | None = None) -> dict:
    evidence = evidence or []
    return {"decision": decision, "selected_ids": [item["id"] for item in evidence],
            "question": question, "evidence": evidence, "reason": reason,
            "ranked_candidate_ids": (ranked_ids or [])[:5]}


def _source_key(item: dict) -> tuple[str, str]:
    source = item.get("source", "")
    if isinstance(source, dict):
        source = source.get("uri") or source.get("path") or source.get("id") or str(source)
    return item.get("project", "").casefold(), str(source)


def resolve_context(request: str, snapshot: dict, memories: list[dict] = (),
                    mode: str = "desktop_memory", now: datetime | None = None) -> dict:
    """Ground a request, or ask one short question when evidence is insufficient.

    Desktop evidence must be timestamped and at most five minutes old; camera
    evidence expires after ten seconds. Explicit historical recall may use older
    memories, but deleted/superseded revisions never become actionable evidence.
    """
    if mode not in MODES:
        raise ValueError(f"Unknown context mode: {mode}")
    if not isinstance(request, str) or not request.strip():
        return _result("clarify", "empty_request", question="What would you like me to remember or open?")
    current = _timestamp(now) or datetime.now(timezone.utc)
    normalized = normalize_snapshot(snapshot)
    text = request.casefold()
    recall = bool(re.search(r"\b(yesterday|previous session|last session|was debugging|were debugging|what i was|what we were|earlier|recall|remembered)\b", text))
    route = _route(request, normalized)
    items = [dict(item, origin="conversation" if item["kind"] == "conversation" else "desktop") for item in normalized["items"]]
    if mode == "conversation_only":
        items = [item for item in items if item["kind"] == "conversation"]
    if mode == "desktop_memory":
        for memory in memories or []:
            if not isinstance(memory, dict) or not memory.get("id"):
                continue
            item = deepcopy(memory)
            item.update(id=str(item["id"]), origin="memory", kind=item.get("kind", "memory"),
                        text=str(item.get("text") or item.get("summary") or ""),
                        project=str(item.get("project") or ""))
            items.append(item)
    # Scope to an explicitly named project; otherwise the currently active one.
    named = {item["project"].casefold() for item in items if item.get("project") and
             re.search(r"(?<!\w)" + re.escape(item["project"].casefold()) + r"(?!\w)", text)}
    if len(named) > 1:
        return _result("clarify", "project_conflict", question="Which project should I use?")
    project = next(iter(named)) if named else normalized["project"].casefold()
    scoped, project_conflicts = [], []
    for item in items:
        if item.get("deleted") or item.get("superseded") or item.get("is_current") is False or item.get("status") in {"deleted", "superseded"}:
            continue
        if project and item.get("project") and item["project"].casefold() != project:
            project_conflicts.append(item)
        else:
            scoped.append(item)
    items = scoped
    # A newer numeric revision of the same source invalidates an older revision.
    revisions: dict[tuple[str, str], int] = {}
    for item in items:
        revision = str(item.get("revision", ""))
        if revision.isdigit() and item.get("source"):
            key = _source_key(item)
            revisions[key] = max(revisions.get(key, -1), int(revision))
    items = [item for item in items if not (str(item.get("revision", "")).isdigit() and item.get("source") and
             int(item["revision"]) < revisions[_source_key(item)])]
    candidates, stale = [], []
    for item in items:
        kind = _source_kind(item)
        if route and kind not in {route, "conversation", "memory"}:
            continue
        # Conversation-only is an explicit ablation: words are evidence but
        # cannot claim a fresh camera observation.
        if route == "camera" and item["kind"] != "camera":
            continue
        if item["origin"] == "memory" and route and kind in {"conversation", "memory"}:
            original_kind = item.get("context_kind") or item.get("source_kind")
            if original_kind and original_kind != route:
                continue
        captured = _timestamp(item.get("captured_at") or item.get("updated_at") or item.get("timestamp") or item.get("created_at"))
        if captured is None and item["origin"] == "conversation":
            age = 0.0  # This is the current request's explicitly supplied history.
        elif captured is None:
            stale.append(item)
            continue
        else:
            age = (current - captured).total_seconds()
        max_age = 10 if item["kind"] == "camera" else 300
        if item["origin"] == "conversation": max_age = 86400
        if item["origin"] == "memory": max_age = 365 * 86400 if recall else 7 * 86400
        if age < -5 or age > max_age:
            stale.append(item)
            continue
        if not item["text"].strip():
            continue
        item["age_seconds"] = round(max(0, age), 3)
        candidates.append(item)
    if recall:
        remembered = [item for item in candidates if item["origin"] == "memory"]
        if remembered:
            candidates = remembered
        else:
            candidates = [item for item in candidates if item["origin"] == "conversation" or item.get("historical")]
            if not candidates:
                return _result("unavailable", "missing_history", question="Which previous session should I look for?")
    else:
        desktop = [item for item in candidates if item["origin"] == "desktop"]
        if desktop:
            candidates = desktop
    if not candidates:
        if route == "camera":
            return _result("unavailable", "camera_unavailable", question="Can you describe what you want me to look at?")
        if stale:
            return _result("clarify", "stale_context", question="Is this still the context you want me to use, or can you show me the current one?")
        if project_conflicts:
            return _result("clarify", "project_conflict", question="Which project do you mean?")
        return _result("unavailable", "missing_context", question="What should I attach this to?")
    query = _tokens(request)
    scored = []
    for item in candidates:
        overlap = len(query & _tokens(item["text"]))
        score = overlap * 4
        if item.get("selected") or item["kind"] == "selection": score += 20
        if item.get("active"): score += 6
        if project and item.get("project", "").casefold() == project: score += 2
        scored.append((score, item))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["id"]))
    ranked_ids = [item["id"] for _, item in scored[:5]]
    top = scored[0][0]
    winners = [item for score, item in scored if score == top]
    if len(winners) > 1:
        # A selected span and its identical containing window are one referent.
        selected = [item for item in winners if item.get("selected") or item["kind"] == "selection"]
        if len(selected) == 1:
            winners = selected
        else:
            return _result("clarify", "ambiguous_candidates", question="Which one do you mean: " + " or ".join(item["id"] for item in winners[:2]) + "?", ranked_ids=ranked_ids)
    chosen = winners[0]
    reason = "memory_recall" if chosen["origin"] == "memory" else "conversation_context" if chosen["origin"] == "conversation" else "fresh_selected_context" if chosen.get("selected") or chosen["kind"] == "selection" else "fresh_desktop_context"
    return _result("resolved", reason, [chosen], ranked_ids=ranked_ids)
