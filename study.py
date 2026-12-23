"""Exam prep for Buddy: research an exam, write complete study notes, quiz, tutor, and judge readiness.

Each exam is a deck in data/study_decks.json:
- outline: the exam's topics and every objective under them, taken from the official guide when found
- sections: study notes per topic, each with things to remember, tips, traps, the objectives it covers,
  and "checks" (practice questions found online, or written by Buddy and labelled as such)
- topics: per-topic mastery counters; questions/missed: quiz history; chat: the tutor conversation
Background jobs and the tutor update decks through update_deck(), which reloads under a lock, so a long
notes build and a chat turn never overwrite each other's fields.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request
from pathlib import Path

import pc_tools
from config import DATA_DIR, LLM

STUDY_FILE = DATA_DIR / "study_decks.json"
_LOCK = threading.RLock()
PRACTICE_HOSTS = ("quizlet.com", "examtopics", "brainscape", "proprofs", "practice", "tutorialsdojo", "khanacademy",
                  "collegeboard", "measureup", "whizlabs", "flashcard")


# ------------------------------------------------------------------ storage
def _load() -> list[dict]:
    if not STUDY_FILE.exists():
        return []
    try:
        data = json.loads(STUDY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(decks: list[dict]) -> None:
    STUDY_FILE.parent.mkdir(parents=True, exist_ok=True)
    STUDY_FILE.write_text(json.dumps(decks, indent=2, ensure_ascii=False), encoding="utf-8")


def list_decks() -> list[dict]:
    with _LOCK:
        return _load()


def get_deck(deck_id: str) -> dict | None:
    with _LOCK:
        return next((d for d in _load() if d["id"] == deck_id), None)


def save_deck(deck: dict) -> None:
    with _LOCK:
        decks = _load()
        for i, d in enumerate(decks):
            if d["id"] == deck["id"]:
                decks[i] = deck
                _save(decks)
                return
        decks.insert(0, deck)
        _save(decks)


def update_deck(deck_id: str, **fields) -> dict | None:
    """Set only the given fields on the latest saved copy of a deck."""
    with _LOCK:
        decks = _load()
        for d in decks:
            if d["id"] == deck_id:
                d.update(fields)
                _save(decks)
                return d
    return None


def delete_deck(deck_id: str) -> None:
    with _LOCK:
        _save([d for d in _load() if d["id"] != deck_id])


# ------------------------------------------------------------------ model helpers
def _study_model() -> str:
    """Choose an installed chat model, honoring the resource monitor when possible."""
    configured = pc_tools.chat_model()
    try:
        models = pc_tools._ollama("/api/tags").get("models", [])
        installed = [m for m in models if m.get("name") and "embed" not in m["name"].lower()]
        names = {m["name"] for m in installed}
        selected = configured if configured in names else next(
            (name for name in names if name.removesuffix(":latest") == configured.removesuffix(":latest")), ""
        )
        if not selected and installed:
            selected = min(installed, key=lambda m: int(m.get("size") or float("inf")))["name"]
        if not selected:
            raise RuntimeError("No chat model is installed. Install one in Tools & MCP.")
        import resource_monitor
        candidate, _, _ = resource_monitor.monitor.effective_model(selected)
        return candidate if candidate in names else selected
    except (OSError, ValueError, KeyError) as exc:
        raise RuntimeError(f"Could not check installed Ollama models: {exc}") from exc


def _ollama_chat(body: dict, timeout: int = 300) -> dict:
    from ollama_client import OllamaError, post_chat_sync

    try:
        return post_chat_sync(LLM.host, body, timeout=timeout).get("message") or {}
    except OllamaError as exc:
        if "404" not in str(exc) and "not found" not in str(exc).lower():
            raise
        replacement = _study_model()
        if replacement == body.get("model"):
            raise
        return post_chat_sync(LLM.host, {**body, "model": replacement}, timeout=timeout).get("message") or {}


def _chat(system: str, user: str, fmt: dict | str | None = None, ctx: int | None = None, max_tokens: int = 4000) -> str:
    model = _study_model()
    pc_tools.enforce_vram_budget(model)
    body: dict = {
        "model": model, "stream": False,
        "options": {"temperature": 0.2 if fmt else 0.4, "num_ctx": ctx or pc_tools.effective_ctx(), "num_predict": max_tokens},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if fmt:
        body["format"] = fmt
    return (_ollama_chat(body).get("content") or "").strip()


def _arr(items: dict) -> dict:
    return {"type": "array", "items": items}


_STR = {"type": "string"}
_STRS = _arr(_STR)
OUTLINE_SCHEMA = {"type": "object", "required": ["summary", "topics"], "properties": {
    "summary": _STR,
    "topics": _arr({"type": "object", "required": ["name", "objectives"], "properties": {
        "name": _STR, "weight": _STR, "objectives": _STRS}})}}
NOTES_SCHEMA = {"type": "object", "required": ["sections"], "properties": {
    "sections": _arr({"type": "object", "required": ["title", "covers", "content", "remember", "tips", "traps"],
                      "properties": {"title": _STR, "covers": _STRS, "content": _STR, "remember": _STRS,
                                     "tips": _STRS, "traps": _STRS}})}}
CHECKS_SCHEMA = {"type": "object", "required": ["items"], "properties": {
    "items": _arr({"type": "object", "required": ["section", "type", "question"], "properties": {
        "section": _STR, "type": {"type": "string", "enum": ["mcq", "flashcard"]}, "question": _STR,
        "options": _STRS, "answer_index": {"type": "integer"}, "answer_from_source": {"type": "boolean"},
        "back": _STR, "explanation": _STR}})}}
QUESTIONS_SCHEMA = {"type": "object", "required": ["questions"], "properties": {
    "questions": _arr({"type": "object", "required": ["topic", "question", "options", "answer_index", "explanation"],
                       "properties": {"topic": _STR, "question": _STR, "options": _STRS,
                                      "answer_index": {"type": "integer"}, "explanation": _STR,
                                      "option_explanations": _STRS}})}}


def _json(system: str, user: str, schema: dict | None = None, max_tokens: int = 4000) -> dict:
    raw = _chat(system, user, fmt=schema or "json", max_tokens=max_tokens)
    raw = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", raw.strip())
    m = re.search(r"\{[\s\S]*\}", raw)
    try:
        data = json.loads(m.group(0) if m else raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _strs(items) -> list[str]:
    return [str(x).strip() for x in (items or []) if str(x).strip()]


# ------------------------------------------------------------------ research
def _search_and_read(queries: list[str], max_pages: int, on_status=None, prefer: tuple[str, ...] = (),
                     page_chars: int = 6000) -> list[tuple[str, str]]:
    """Run web searches, then read the best pages. Returns [(url, text)] including the search snippets."""
    found: list[str] = []
    out: list[tuple[str, str]] = []
    for q in queries:
        if on_status:
            on_status(f"Searching the web for \u201c{q}\u201d")
        res = pc_tools.web_search(q)
        out.append((f"search: {q}", res[:2500]))
        for url in re.findall(r"https?://\S+", res):
            if url not in found:
                found.append(url)
    if prefer:
        found.sort(key=lambda u: not any(h in u.lower() for h in prefer))
    for url in found[:max_pages]:
        if on_status:
            on_status("Reading " + re.sub(r"^https?://(www\.)?", "", url)[:60])
        text = pc_tools.read_webpage(url)
        if text and not text.startswith(("The page", "read_webpage failed")) and len(text) > 200:
            out.append((url, text[:page_chars]))
    return out


def _read_notes(paths: list[str], on_status=None) -> list[tuple[str, str]]:
    out = []
    for raw in paths or []:
        p = Path(raw)
        files = [f for f in sorted(p.rglob("*")) if f.is_file()][:20] if p.is_dir() else [p]
        for f in files:
            if f.suffix.lower() not in {".txt", ".md", ".pdf", ".docx"} or not f.exists():
                continue
            if on_status:
                on_status(f"Reading {f.name}")
            out.append((str(f), pc_tools.read_file(str(f))[:8000]))
    return out


def _bundle(pages: list[tuple[str, str]], limit: int = 20000) -> str:
    return "\n\n---\n\n".join(f"[{src}]\n{text}" for src, text in pages)[:limit]


# ------------------------------------------------------------------ exam creation
def create_exam_deck(exam_name: str, note_paths: list[str] | None = None, on_status=None) -> dict:
    """Find the exam's official outline online (plus any notes the user gave) and start a deck."""
    pages = _read_notes(note_paths or [], on_status)
    pages += _search_and_read(
        [f"{exam_name} official exam guide objectives domains", f"{exam_name} syllabus topics"], 3, on_status,
        page_chars=14000)
    if on_status:
        on_status("Mapping every exam objective")
    data = _json(
        "You map exams for a student who cannot afford to miss anything. Return JSON: "
        '{"summary": "2 sentences about the exam (format, length, passing score if known)", '
        '"topics": [{"name": "Domain or unit name", "weight": "e.g. 24% if known else empty", '
        '"objectives": ["every objective, skill or subtopic listed under it"]}]}. '
        "Use the official exam guide or syllabus in the material when present and keep every listed objective; "
        "do not merge or drop items. Otherwise build the most complete outline the material supports.",
        f"Exam: {exam_name}\n\nMaterial:\n{_bundle(pages, 20000)}",
        OUTLINE_SCHEMA, 4000,
    )
    outline = []
    for t in data.get("topics") or []:
        if isinstance(t, dict) and str(t.get("name", "")).strip():
            outline.append({"name": str(t["name"]).strip(), "weight": str(t.get("weight") or "").strip(),
                            "objectives": _strs(t.get("objectives"))})
    if not outline:
        raise RuntimeError("Couldn't map the exam outline from the material found. Try creating the exam again.")
    deck = {
        "id": f"exam-{int(time.time() * 1000)}",
        "name": exam_name.strip(),
        "summary": str(data.get("summary", "")).strip(),
        "notes": list(note_paths or []),
        "sources": [src for src, _ in pages if src.startswith(("http", "C:", "D:", "/"))],
        "material": _bundle(pages, 16000),
        "outline": outline,
        "topics": [{"name": t["name"], "summary": ", ".join(t["objectives"][:4]), "correct": 0, "attempts": 0}
                   for t in outline],
        "sections": [],
        "coverage": {},
        "questions": [],
        "missed": [],
        "chat": [],
        "created_at": time.time(),
    }
    save_deck(deck)
    return deck


# ------------------------------------------------------------------ study notes
NOTES_PROMPT = """You write exam study notes for a student who cannot afford to lose points.
Return JSON: {"sections": [{"title": "...", "covers": ["exact objective text this section teaches"],
"content": "Markdown: definitions, how it works, key facts, numbers, comparisons, short examples",
"remember": ["facts the exam expects you to know cold"],
"tips": ["exam technique: how to recognize and answer questions on this"],
"traps": ["common wrong answers and confusions to avoid"]}]}
Rules: every objective listed must appear in some section's "covers", copied exactly. Prefer one section per objective
or per small group of closely related objectives. Be specific and accurate; use the material, and say when something
varies by version or region. No filler."""

CHECKS_PROMPT = """Extract practice questions and flashcards that actually appear in the pages below. Return JSON:
{"items": [{"section": "one of the section titles given", "type": "mcq" or "flashcard",
"question": "question text, or the flashcard term", "options": ["for mcq: every option as written"],
"answer_index": 0, "answer_from_source": true, "back": "for flashcards: the definition", "source": "page URL"}]}
Copy questions as written; never invent one. For mcq, answer_index is the correct option: if the page does not say,
choose the best answer yourself and set answer_from_source to false. Return {"items": []} if the pages have none."""

GEN_CHECKS_PROMPT = """Write exam-style multiple-choice questions that test the study notes below. Return JSON:
{"items": [{"section": "one of the section titles given", "question": "...", "options": ["4 options"],
"answer_index": 0, "explanation": "why the answer is right and the others are wrong"}]}"""


def _clean_check(item: dict, titles: list[str], topic: str, kind: str, source: str = "") -> dict | None:
    if not isinstance(item, dict) or not str(item.get("question", "")).strip():
        return None
    section = str(item.get("section") or "").strip()
    if _norm(section) not in {_norm(t) for t in titles}:
        section = titles[0] if titles else ""
    ctype = "flashcard" if item.get("type") == "flashcard" else "mcq"
    check = {"id": f"c-{time.time_ns()}", "topic": topic, "section": section, "type": ctype, "kind": kind,
             "question": str(item["question"]).strip(), "source": str(item.get("source") or source).strip(),
             "explanation": str(item.get("explanation") or "").strip()}
    if ctype == "flashcard":
        back = str(item.get("back") or "").strip()
        if not back:
            return None
        check["back"] = back
        return check
    opts = _strs(item.get("options"))
    idx = item.get("answer_index")
    if not 2 <= len(opts) <= 6 or not isinstance(idx, int) or not 0 <= idx < len(opts):
        return None
    check.update(options=opts, answer_index=idx,
                 answer_from_source=bool(item.get("answer_from_source", kind == "generated")) if kind == "online" else False)
    return check


def _topic_notes(deck: dict, topic: dict, on_status=None, objectives: list[str] | None = None) -> list[dict]:
    """Research one topic and write its sections with side checks."""
    name, exam = topic["name"], deck["name"]
    subject = exam if _norm(name) in _norm(exam) else f"{exam} {name}"
    objectives = objectives if objectives is not None else topic.get("objectives") or []
    teach = _search_and_read([f"{subject} explained study guide"], 2, on_status)
    practice = _search_and_read([f"{subject} practice questions", f"{subject} quizlet flashcards"], 3,
                                on_status, prefer=PRACTICE_HOSTS)
    if on_status:
        on_status(f"Writing notes: {name}")
    data = _json(
        NOTES_PROMPT,
        f"Exam: {exam}\nTopic: {name}\nObjectives to cover:\n" + "\n".join(f"- {o}" for o in objectives or [name])
        + f"\n\nMaterial:\n{_bundle(teach, 9000)}\n\nExam guide notes:\n{deck.get('material', '')[:4000]}",
        NOTES_SCHEMA, 7000,
    )
    sections = []
    for s in data.get("sections") or []:
        if not isinstance(s, dict) or not str(s.get("content", "")).strip():
            continue
        sections.append({
            "id": f"s-{time.time_ns()}", "topic": name, "title": str(s.get("title") or name).strip(),
            "content": str(s["content"]).strip(), "covers": _strs(s.get("covers")),
            "remember": _strs(s.get("remember")), "tips": _strs(s.get("tips")), "traps": _strs(s.get("traps")),
            "checks": [], "sources": [src for src, _ in teach if src.startswith("http")],
        })
    if not sections:
        return []
    titles = [s["title"] for s in sections]
    checks: list[dict] = []
    pages = [(src, text) for src, text in practice if src.startswith("http")]
    if pages:
        if on_status:
            on_status(f"Pulling practice questions for {name}")
        found = _json(CHECKS_PROMPT, f"Section titles: {json.dumps(titles)}\n\n{_bundle(pages, 12000)}", CHECKS_SCHEMA)
        page_text = [(src, _norm(text)) for src, text in pages]
        for item in found.get("items") or []:
            c = _clean_check(item, titles, name, "online")
            if not c:
                continue
            probe = _norm(c["question"])[:60]
            page = next((src for src, text in page_text if probe and probe in text), None)
            if page:
                c["source"] = page
                checks.append(c)
    if len(checks) < len(sections):
        if on_status:
            on_status(f"Writing practice questions for {name}")
        notes_text = "\n\n".join(f"## {s['title']}\n{s['content'][:1500]}" for s in sections)
        gen = _json(GEN_CHECKS_PROMPT, f"Section titles: {json.dumps(titles)}\nWrite {max(2, len(sections))} questions.\n\n{notes_text}",
                    CHECKS_SCHEMA)
        for item in gen.get("items") or []:
            c = _clean_check(item, titles, name, "generated")
            if c:
                checks.append(c)
    for c in checks:
        sec = next((s for s in sections if _norm(s["title"]) == _norm(c["section"])), sections[0])
        sec["checks"].append(c)
    return sections


def coverage(deck: dict) -> dict:
    """Which outline objectives no section claims to cover."""
    covered = {_norm(c) for s in deck.get("sections") or [] for c in s.get("covers") or []}
    titles = " ".join(_norm(s.get("title", "")) for s in deck.get("sections") or [])
    total, missing = 0, []
    for t in deck.get("outline") or []:
        for o in t.get("objectives") or []:
            total += 1
            n = _norm(o)
            if n not in covered and not any(n in c or c in n for c in covered if c) and n not in titles:
                missing.append({"topic": t["name"], "objective": o})
    return {"total": total, "covered": total - len(missing), "missing": missing, "checked_at": time.time()}


def build_study_notes(deck_id: str, on_status=None, on_progress=None, only_topics: list[str] | None = None) -> dict | None:
    """Write notes topic by topic (saving as it goes), then check coverage and fill any gaps once."""
    deck = get_deck(deck_id)
    if not deck:
        return None
    outline = deck.get("outline") or [{"name": t["name"], "weight": "", "objectives": []} for t in deck.get("topics") or []]
    if not outline:
        outline = [{"name": deck["name"], "weight": "", "objectives": []}]
    if not deck.get("outline"):
        update_deck(deck_id, outline=outline)
    targets = [t for t in outline if not only_topics or _norm(t["name"]) in {_norm(x) for x in only_topics}]
    for i, topic in enumerate(targets, 1):
        if on_status:
            on_status(f"Topic {i} of {len(targets)}: {topic['name']}")
        new = _topic_notes(deck, topic, on_status)
        if not new:
            continue
        latest = get_deck(deck_id) or deck
        kept = [s for s in latest.get("sections") or [] if _norm(s["topic"]) != _norm(topic["name"])]
        deck = update_deck(deck_id, sections=kept + new) or deck
        if on_progress:
            on_progress()
    deck = get_deck(deck_id) or deck
    cov = coverage(deck)
    if cov["missing"]:
        by_topic: dict[str, list[str]] = {}
        for m in cov["missing"]:
            by_topic.setdefault(m["topic"], []).append(m["objective"])
        for tname, objs in by_topic.items():
            if on_status:
                on_status(f"Filling {len(objs)} gap{'s' if len(objs) != 1 else ''} in {tname}")
            topic = next((t for t in outline if t["name"] == tname), {"name": tname, "objectives": objs})
            extra = _topic_notes(deck, topic, on_status, objectives=objs)
            if extra:
                latest = get_deck(deck_id) or deck
                deck = update_deck(deck_id, sections=(latest.get("sections") or []) + extra) or deck
                if on_progress:
                    on_progress()
        cov = coverage(get_deck(deck_id) or deck)
    return update_deck(deck_id, coverage=cov)


def add_topic(deck_id: str, name: str, on_status=None, on_progress=None) -> dict | None:
    """Add a topic the user asked for (a pivot) to the outline and write its notes."""
    deck = get_deck(deck_id)
    if not deck:
        return None
    if not any(_norm(t["name"]) == _norm(name) for t in deck.get("outline") or []):
        outline = (deck.get("outline") or []) + [{"name": name, "weight": "", "objectives": [name]}]
        topics = (deck.get("topics") or []) + [{"name": name, "summary": "", "correct": 0, "attempts": 0}]
        update_deck(deck_id, outline=outline, topics=topics)
    return build_study_notes(deck_id, on_status, on_progress, only_topics=[name])


# ------------------------------------------------------------------ quizzes and progress
def _clean_questions(raw_qs: list, fallback_topic: str) -> list[dict]:
    out = []
    for q in raw_qs:
        if not isinstance(q, dict):
            continue
        opts = _strs(q.get("options"))
        idx = q.get("answer_index", 0)
        if len(opts) != 4 or not q.get("question") or not isinstance(idx, int) or not 0 <= idx <= 3:
            continue
        out.append({"id": f"q-{time.time_ns()}", "topic": str(q.get("topic") or fallback_topic).strip(),
                    "question": str(q["question"]).strip(), "options": opts, "answer_index": idx,
                    "explanation": str(q.get("explanation") or "").strip(),
                    "option_explanations": _strs(q.get("option_explanations"))})
    return out


def generate_quiz(deck_id: str, count: int = 6, focus: list[str] | None = None, on_status=None) -> list[dict]:
    """New questions on the given topics, or on the weakest and untested topics."""
    deck = get_deck(deck_id)
    if not deck:
        return []
    if not focus:
        ranked = sorted(deck["topics"], key=lambda t: (t["attempts"] > 0, (t["correct"] / t["attempts"]) if t["attempts"] else 0.0))
        focus = [t["name"] for t in ranked[:4]]
    if on_status:
        on_status(f"Writing {count} questions on {', '.join(focus[:3])}")
    notes = "\n\n".join(f"## {s['title']}\n{s['content'][:1200]}" for s in deck.get("sections") or []
                        if any(_norm(f) in _norm(s["topic"]) or _norm(s["topic"]) in _norm(f) for f in focus))
    recent = [q["question"] for q in (deck.get("questions") or [])[-15:]]
    data = _json(
        'You write exam-style questions. Return JSON: {"questions": [{"topic": "...", "question": "...", '
        '"options": ["4 options"], "answer_index": 0, "explanation": "overall explanation", '
        '"option_explanations": ["why option A is right or wrong", "why B", "why C", "why D"]}]}',
        f"Exam: {deck['name']}\nWrite exactly {count} new multiple-choice questions on: {', '.join(focus)}.\n"
        f"Do not repeat:\n" + "\n".join(recent) + f"\n\nStudy notes:\n{notes[:9000]}\n\nReference:\n{deck.get('material', '')[:5000]}",
        QUESTIONS_SCHEMA,
    )
    qs = _clean_questions(data.get("questions") or [], focus[0])
    if qs:
        update_deck(deck_id, questions=((get_deck(deck_id) or deck).get("questions") or []) + qs)
    return qs


def explain_options(question: dict) -> list[str]:
    """Generate explanations in option order for older or incomplete questions."""
    schema = {"type": "object", "required": ["option_explanations"],
              "properties": {"option_explanations": _STRS}}
    data = _json("Explain each multiple-choice option separately. Return JSON with option_explanations, an array of four explanations in option order. Explain why each is correct or incorrect.",
                 json.dumps({"question": question.get("question"), "options": question.get("options"),
                             "answer_index": question.get("answer_index"), "existing_explanation": question.get("explanation", "")}), schema)
    explanations = _strs(data.get("option_explanations"))
    if len(explanations) != len(question.get("options") or []):
        raise ValueError("The model did not provide an explanation for every option. Try again.")
    return explanations


def record_answer(deck_id: str, question: dict, chosen_index: int) -> bool:
    correct = chosen_index == question.get("answer_index")
    with _LOCK:
        deck = get_deck(deck_id)
        if not deck:
            return correct
        tname = _norm(question.get("topic", ""))
        topic = next((t for t in deck["topics"] if _norm(t["name"]) == tname), None) or (deck["topics"] or [None])[0]
        if topic is not None:
            topic["attempts"] = int(topic.get("attempts", 0)) + 1
            topic["correct"] = int(topic.get("correct", 0)) + (1 if correct else 0)
        missed = deck.get("missed") or []
        if not correct and question.get("options"):
            missed.append({"topic": question.get("topic", ""), "question": question["question"],
                           "your_answer": question["options"][chosen_index],
                           "right_answer": question["options"][question["answer_index"]],
                           "explanation": question.get("explanation", "")})
        update_deck(deck_id, topics=deck["topics"], missed=missed[-30:])
    return correct


def readiness(deck: dict) -> dict:
    topics = deck.get("topics") or []
    att = sum(t.get("attempts", 0) for t in topics)
    cor = sum(t.get("correct", 0) for t in topics)
    pct = round(100 * cor / att) if att else 0
    weak, strong, untested = [], [], []
    for t in topics:
        a, c = t.get("attempts", 0), t.get("correct", 0)
        if a == 0:
            untested.append(t["name"])
        elif c / a >= 0.8 and a >= 3:
            strong.append(t["name"])
        else:
            weak.append(t["name"])
    cov = deck.get("coverage") or {}
    gaps = len(cov.get("missing") or [])
    if att == 0:
        status, color, note = "Not started", "#9A9A9A", "Read the notes, then take a quiz to see where you stand."
    elif not untested and not weak and pct >= 85 and not gaps:
        status, color, note = "You're good to go", "#30D158", f"{pct}% across all {len(topics)} topics, every topic at 80% or better."
    elif pct >= 70 and len(weak) + len(untested) <= 2:
        status, color, note = "Getting close", "#F5A03C", f"{pct}% overall. Left to firm up: {', '.join(weak + untested)}."
    else:
        status, color, note = "Keep practicing", "#FF453A", f"{pct}% overall. Weak or untested: {len(weak) + len(untested)} topics."
    return {"pct": pct, "attempts": att, "status": status, "color": color, "note": note,
            "weak": weak, "strong": strong, "untested": untested}


def teach_weak_spots(deck: dict) -> str:
    r = readiness(deck)
    targets = r["weak"] or r["untested"] or [t["name"] for t in deck.get("topics", [])[:3]]
    missed = "\n".join(f"- [{m['topic']}] {m['question']} | you: {m['your_answer']} | right: {m['right_answer']}"
                       for m in (deck.get("missed") or [])[-10:]) or "(none yet)"
    notes = "\n\n".join(f"## {s['title']}\n{s['content'][:1000]}" for s in deck.get("sections") or []
                        if s["topic"] in targets)
    return _chat(
        "You are an exam tutor. Teach the student's weak topics: explain each mistake they made and why the right "
        "answer is right, then the concepts behind it, with examples, memory tricks and exam traps. Markdown, concise.",
        f"Exam: {deck['name']}\nWeak topics: {', '.join(targets)}\nMissed questions:\n{missed}\n\nNotes:\n{notes[:9000]}",
    )


# ------------------------------------------------------------------ tutor chat
TUTOR_TOOLS = [
    {"type": "function", "function": {
        "name": "start_quiz", "description": "Open a quiz in the Study page on the topics the student names.",
        "parameters": {"type": "object", "properties": {
            "topics": {"type": "array", "items": {"type": "string"}}, "count": {"type": "integer"}},
            "required": ["topics"]}}},
    {"type": "function", "function": {
        "name": "add_study_topic", "description": "Add a topic to this exam's outline and write study notes for it "
        "(researching online). Use when the student wants to study something the notes don't cover yet.",
        "parameters": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}}},
]


def tutor_chat(deck_id: str, user_text: str, current_question: dict | None = None, on_status=None,
               on_progress=None, on_delta=None) -> dict:
    """One tutor turn. Returns {"reply": str, "quiz": [questions] or None}."""
    deck = get_deck(deck_id)
    if not deck:
        return {"reply": "This exam was deleted.", "quiz": None}
    history = (deck.get("chat") or []) + [{"role": "user", "content": user_text, "ts": time.time()}]
    update_deck(deck_id, chat=history)
    r = readiness(deck)
    outline = "\n".join(f"- {t['name']}: {', '.join(t.get('objectives') or [])[:300]}" for t in deck.get("outline") or [])
    system = [
        f"You are a sharp, encouraging tutor preparing the student for: {deck['name']}.",
        f"Exam outline:\n{outline}",
        f"Readiness: {r['status']} ({r['pct']}%). Weak: {', '.join(r['weak']) or 'none'}. Untested: {', '.join(r['untested']) or 'none'}.",
        "Teach clearly and accurately, follow the student's lead when they redirect or pivot, and use the tools: search the "
        "web and read pages (Quizlet sets, study guides, official docs), read files on this PC, start_quiz to quiz them, "
        "add_study_topic to write notes on something new. Format with Markdown.",
    ]
    if current_question:
        system.append(f"The student is on this question ({current_question.get('topic', '')}): {current_question['question']}"
                      f" Options: {current_question.get('options')}")
    msgs = [{"role": "system", "content": "\n\n".join(system)}]
    msgs += [{"role": m["role"], "content": m["content"]} for m in history[-14:]]
    tools = pc_tools.all_tools() + TUTOR_TOOLS
    reply, quiz, gathered = "", None, ""
    for round_no in range(10):
        model = _study_model()
        pc_tools.enforce_vram_budget(model)
        body = {"model": model, "stream": False, "messages": msgs,
                "options": {"temperature": 0.4, "num_ctx": pc_tools.effective_ctx()}}
        try:
            capabilities = pc_tools._ollama("/api/show", {"model": model}).get("capabilities")
        except Exception:
            capabilities = None
        if round_no < 9 and (not isinstance(capabilities, list) or "tools" in capabilities):
            body["tools"] = tools
        if on_delta is None:
            msg = _ollama_chat(body)
        else:
            import cloud_brain
            body["stream"] = True
            content, calls = "", []
            for chunk in cloud_brain.chat_stream(body, False):
                part = chunk.get("message") or {}
                content += part.get("content") or ""
                calls.extend(part.get("tool_calls") or [])
                if part.get("content"):
                    on_delta(content)
            msg = {"content": content, "tool_calls": calls}
        calls = msg.get("tool_calls") or []
        if not calls:
            reply = (msg.get("content") or "").strip()
            break
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for call in calls:
            fn = call.get("function") or {}
            name, args = fn.get("name", ""), fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            if name == "start_quiz":
                quiz = generate_quiz(deck_id, int(args.get("count") or 6), _strs(args.get("topics")), on_status)
                out = f"Opened a {len(quiz)}-question quiz." if quiz else "Could not write that quiz."
            elif name == "add_study_topic":
                topic = str(args.get("topic") or "").strip()
                add_topic(deck_id, topic, on_status, on_progress)
                out = f"Wrote study notes for {topic}; they are in the Notes tab."
            else:
                if on_status:
                    on_status(pc_tools.describe(name, args))
                out = pc_tools.run(name, args)
                if name in ("web_search", "read_webpage", "read_file"):
                    gathered += "\n\n" + out[:2500]
            msgs.append({"role": "tool", "tool_name": name, "content": out})
    reply = reply or "(no reply)"
    latest = get_deck(deck_id) or deck
    chat = (latest.get("chat") or []) + [{"role": "assistant", "content": reply, "ts": time.time()}]
    fields: dict = {"chat": chat[-60:]}
    if gathered:
        fields["material"] = ((latest.get("material") or "") + gathered)[-24000:]
    update_deck(deck_id, **fields)
    return {"reply": reply, "quiz": quiz}


def post_tutor_message(deck_id: str, text: str) -> None:
    deck = get_deck(deck_id)
    if deck:
        update_deck(deck_id, chat=((deck.get("chat") or []) + [{"role": "assistant", "content": text, "ts": time.time()}])[-60:])
