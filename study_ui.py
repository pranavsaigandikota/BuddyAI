"""Study page: exams listed like chats; each exam has a tutor chat, complete study notes, quizzes and progress."""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMenu, QMessageBox,
    QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

import study
from mascot import Mascot, bubble_color
from workspace_ui import (
    G, ChatView, CircleButton, Clickable, Composer, MessageRow, SidebarRow, SuggestionCard, _inline, card_row,
    clear_layout, group_label, icon_button, label, make_card, render_md,
)

TUTOR_NAME, TUTOR_COLOR, TUTOR_LOOK = "Study Tutor", "#3EC5A8", "study-tutor"
CALLOUTS = {"remember": ("Remember", "#3EC5A8", "#0F2420"), "tips": ("Exam tips", "#F5A03C", "#2A2012"),
            "traps": ("Watch out", "#FF6B5E", "#2A1513")}
LETTERS = "ABCDEF"
SUGGESTIONS = [
    ("study", "Teach me from the start", "Topic by topic",
     "Walk me through this exam topic by topic, starting with the most important one."),
    ("globe", "Find Quizlet sets and guides", "The best material online",
     "Find the best Quizlet sets, practice tests and study guides for this exam online."),
    ("chat", "Quiz me on my weak spots", "A short quiz", "Quiz me on the topics I'm weakest at."),
    ("info", "What's on this exam?", "Format, scoring, priorities",
     "What's the format of this exam, how is it scored, and what matters most?"),
]


def rich(html_text: str, size: str = "10.5pt") -> QLabel:
    lbl = QLabel(html_text)
    lbl.setWordWrap(True)
    lbl.setTextFormat(Qt.TextFormat.RichText)
    lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
    lbl.setOpenExternalLinks(True)
    lbl.setStyleSheet(f"font-size: {size}; background: transparent;")
    return lbl


def host(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url).split("/")[0]


class OptionButton(Clickable):
    """An answer option that wraps long text."""

    STATES = {
        "idle": "background:#1A1A1A; border:1px solid rgba(245,245,245,0.12);",
        "right": "background:#153620; border:1px solid #30D158;",
        "wrong": "background:#3A1616; border:1px solid #FF453A;",
        "dim": "background:#141414; border:1px solid rgba(245,245,245,0.06);",
    }

    def __init__(self, letter: str, text: str, compact: bool) -> None:
        super().__init__()
        self.setObjectName("option")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        h = QHBoxLayout(self)
        h.setContentsMargins(*((9, 6, 9, 6) if compact else (14, 10, 14, 10)))
        h.setSpacing(8)
        h.addWidget(label(f"{letter}.", "caption"), 0, Qt.AlignmentFlag.AlignTop)
        text_lbl = label(text, wrap=True)
        text_lbl.setStyleSheet(f"font-size: {'9pt' if compact else '10.5pt'}; background: transparent;")
        h.addWidget(text_lbl, 1)
        self.set_state("idle")

    def set_state(self, state: str) -> None:
        self.setStyleSheet(f"QFrame#option {{ {self.STATES[state]} border-radius: 10px; }}")
        if state != "idle":
            self.setCursor(Qt.CursorShape.ArrowCursor)


class QuestionCard(QFrame):
    """A multiple-choice question or flashcard. Answers count toward topic mastery."""

    answered = pyqtSignal(bool)
    explanations_ready = pyqtSignal(object, str)

    def __init__(self, deck_id: str, q: dict, compact: bool = False) -> None:
        super().__init__()
        self.deck_id, self.q, self.done = deck_id, q, False
        self.explanations_ready.connect(self._show_explanations)
        self.setObjectName("checkCard" if compact else "card")
        if compact:
            self.setStyleSheet("QFrame#checkCard { background: #1A1A1A; border-radius: 10px; }")
        v = QVBoxLayout(self)
        v.setContentsMargins(*((12, 10, 12, 12) if compact else (18, 16, 18, 16)))
        v.setSpacing(7 if compact else 10)
        text = label(q["question"], wrap=True)
        text.setStyleSheet(f"font-size: {'9.5pt' if compact else '12.5pt'}; font-weight: 600; background: transparent;")
        v.addWidget(text)
        self.opts: list[OptionButton] = []
        self.feedback = label("", wrap=True)
        self.feedback.setStyleSheet(
            f"font-size: {'9pt' if compact else '10.5pt'}; background: #111111; border-radius: 8px; padding: 8px 10px;")
        self.feedback.hide()
        if q.get("type") == "flashcard":
            back = label(q.get("back", ""), wrap=True)
            back.setStyleSheet("font-size: 9.5pt; background: #111111; border-radius: 8px; padding: 8px 10px;")
            back.hide()
            show = QPushButton("Show answer")
            show.clicked.connect(lambda: (back.show(), show.hide()))
            v.addWidget(back)
            v.addWidget(show)
        else:
            for i, opt in enumerate(q.get("options") or []):
                b = OptionButton(LETTERS[i], opt, compact)
                b.clicked.connect(lambda i=i: self._choose(i))
                v.addWidget(b)
                self.opts.append(b)
            v.addWidget(self.feedback)
            self.explain_retry = QPushButton("Explain every option")
            self.explain_retry.clicked.connect(self._load_explanations)
            self.explain_retry.hide()
            v.addWidget(self.explain_retry)
        if compact:
            src = q.get("source", "")
            if q.get("kind") == "online" and src.startswith("http"):
                v.addWidget(rich(f"<a style='color:#459FFE; text-decoration:none' href='{src}'>From {host(src)}</a>", "8.5pt"))
            else:
                v.addWidget(label("Practice question written by Buddy", "caption"))

    def _choose(self, i: int) -> None:
        if self.done:
            return
        self.done = True
        ans = self.q["answer_index"]
        ok = study.record_answer(self.deck_id, self.q, i)
        for j, b in enumerate(self.opts):
            b.set_state("right" if j == ans else "wrong" if j == i else "dim")
        text = "Correct." if ok else f"Not quite. The answer is {LETTERS[ans]}."
        if self.q.get("kind") == "online" and not self.q.get("answer_from_source", True):
            text += " The source didn't give an answer, so this is Buddy's pick. Double-check it."
        if self.q.get("explanation"):
            text += "\n\n" + self.q["explanation"]
        self.feedback.setText(text)
        self.feedback.show()
        explanations = self.q.get("option_explanations") or []
        if len(explanations) == len(self.opts) and all(str(item).strip() for item in explanations):
            self._show_explanations(explanations, "")
        else:
            self._load_explanations()
        self.answered.emit(ok)

    def _load_explanations(self) -> None:
        self.explain_retry.setEnabled(False)
        self.explain_retry.setText("Preparing explanations…")
        self.explain_retry.show()

        def run() -> None:
            try:
                explanations = study.explain_options(self.q)
                self.explanations_ready.emit(explanations, "")
            except Exception as exc:
                try:
                    self.explanations_ready.emit([], str(exc))
                except RuntimeError:
                    pass

        threading.Thread(target=run, daemon=True).start()

    def _show_explanations(self, explanations, error: str) -> None:
        if error:
            self.explain_retry.setText("Couldn't prepare explanations — try again")
            self.explain_retry.setToolTip(error)
            self.explain_retry.setEnabled(True)
            self.explain_retry.show()
            return
        self.q["option_explanations"] = explanations
        details = "\n\n".join(f"{LETTERS[i]}. {self.q['options'][i]}\n{explanation}"
                              for i, explanation in enumerate(explanations))
        self.feedback.setText(self.feedback.text() + "\n\n" + details)
        self.explain_retry.hide()


class StudyPage(QWidget):
    status = pyqtSignal(str, str)         # job key, message
    chat_delta = pyqtSignal(str, str)     # deck id, accumulated response
    done = pyqtSignal(str, str, object)   # job kind, deck id, payload
    progress = pyqtSignal(str)            # deck id whose notes grew

    def __init__(self) -> None:
        super().__init__()
        self.deck_id: str | None = None
        self.jobs: dict[str, str] = {}
        self.current_tab = "chat"
        self.quiz: list[dict] = []
        self.quiz_idx = 0
        self.quiz_score = 0
        self.quiz_answered = 0
        self.last_result: tuple[int, int] | None = None
        self.ask_about: dict | None = None
        self.live_row: MessageRow | None = None
        self.status.connect(self._on_status)
        self.chat_delta.connect(self._on_chat_delta)
        self.done.connect(self._on_done)
        self.progress.connect(self._on_progress)

        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        side = QFrame()
        side.setObjectName("studyList")
        side.setFixedWidth(236)
        side.setStyleSheet("QFrame#studyList { background: rgba(245,245,245,0.03); "
                           "border-right: 1px solid rgba(245,245,245,0.06); }")
        sv = QVBoxLayout(side)
        sv.setContentsMargins(12, 18, 12, 12)
        sv.setSpacing(2)
        head = QHBoxLayout()
        head.addWidget(label("Exams", "title"), 1)
        add = icon_button("add", "New exam", 28)
        add.clicked.connect(self.new_exam)
        head.addWidget(add)
        sv.addLayout(head)
        sv.addSpacing(8)
        self.list_box = QVBoxLayout()
        self.list_box.setSpacing(2)
        sv.addLayout(self.list_box)
        sv.addStretch(1)
        root.addWidget(side)

        self.main_stack = QStackedWidget()
        self.main_stack.addWidget(self._empty_state())
        main = QWidget()
        mv = QVBoxLayout(main)
        mv.setContentsMargins(28, 16, 28, 0)
        mv.setSpacing(8)
        top = QHBoxLayout()
        top.setSpacing(10)
        self.title = label("", "largeTitle")
        top.addWidget(self.title)
        self.badge = QLabel()
        top.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignVCenter)
        top.addStretch(1)
        self.tab_btns: dict[str, QPushButton] = {}
        for key, text in (("chat", "Chat"), ("notes", "Notes"), ("quiz", "Quiz"), ("progress", "Progress")):
            b = QPushButton(text)
            b.setObjectName("nav")
            b.setCheckable(True)
            b.clicked.connect(lambda _c=False, k=key: self.show_tab(k))
            top.addWidget(b)
            self.tab_btns[key] = b
        mv.addLayout(top)
        self.status_lbl = label("", "caption")
        self.status_lbl.hide()
        mv.addWidget(self.status_lbl)
        self.tabs = QStackedWidget()
        self.chat_tab = self._build_chat_tab()
        self.notes_scroll, self.notes_body = self._scroll_tab(1000)
        self.quiz_scroll, self.quiz_body = self._scroll_tab(760)
        self.progress_scroll, self.progress_body = self._scroll_tab(760)
        for w in (self.chat_tab, self.notes_scroll, self.quiz_scroll, self.progress_scroll):
            self.tabs.addWidget(w)
        mv.addWidget(self.tabs, 1)
        self.main_stack.addWidget(main)
        root.addWidget(self.main_stack, 1)

    # ------------------------------------------------------------------ layout pieces
    def _empty_state(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.addStretch(2)
        m = Mascot(TUTOR_LOOK, TUTOR_COLOR, 64)
        v.addWidget(m, 0, Qt.AlignmentFlag.AlignHCenter)
        t = label("Get ready for an exam", "largeTitle")
        v.addWidget(t, 0, Qt.AlignmentFlag.AlignHCenter)
        sub = label("Buddy finds the official outline online, writes study notes that cover every objective with tips "
                    "and real practice questions, tutors you, and tells you when you're ready.", "caption", wrap=True)
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sub.setFixedWidth(460)
        sub.ensurePolished()                                    # the height depends on the font from the stylesheet
        sub.setMinimumHeight(sub.heightForWidth(460) + 24)      # a centred layout doesn't ask for it by itself
        v.addWidget(sub, 0, Qt.AlignmentFlag.AlignHCenter)
        v.addSpacing(10)
        b = QPushButton("New exam")
        b.setObjectName("primary")
        b.clicked.connect(self.new_exam)
        v.addWidget(b, 0, Qt.AlignmentFlag.AlignHCenter)
        self.empty_status = label("", "caption")
        v.addWidget(self.empty_status, 0, Qt.AlignmentFlag.AlignHCenter)
        v.addStretch(3)
        return w

    def _scroll_tab(self, width: int) -> tuple[QScrollArea, QVBoxLayout]:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        outer = QHBoxLayout(inner)
        outer.setContentsMargins(0, 8, 0, 28)
        outer.addStretch(1)
        col = QWidget()
        col.setMaximumWidth(width)
        col.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        outer.addWidget(col, 100)
        outer.addStretch(1)
        v = QVBoxLayout(col)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(12)
        body = QVBoxLayout()
        body.setSpacing(12)
        v.addLayout(body)
        v.addStretch(1)
        scroll.setWidget(inner)
        return scroll, body

    def _build_chat_tab(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.chat = ChatView()
        v.addWidget(self.chat, 1)
        wrap = QHBoxLayout()
        wrap.setContentsMargins(0, 6, 0, 18)
        wrap.addStretch(1)
        card = QFrame()
        card.setObjectName("composer")
        card.setMaximumWidth(760)
        card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        cv = QVBoxLayout(card)
        cv.setContentsMargins(9, 9, 9, 9)
        cv.setSpacing(6)
        self.about = QFrame()
        self.about.setObjectName("chip")
        ah = QHBoxLayout(self.about)
        ah.setContentsMargins(10, 4, 4, 4)
        self.about_lbl = label("")
        ah.addWidget(self.about_lbl, 1)
        x = icon_button("close", "Stop asking about this question", 22)
        x.setStyleSheet("font-size: 7pt;")
        x.clicked.connect(lambda: self.set_ask_about(None))
        ah.addWidget(x)
        self.about.hide()
        cv.addWidget(self.about)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.composer = Composer()
        self.composer.setPlaceholderText("Ask your tutor, paste a link, or say what to study next")
        self.composer.submitted.connect(self.send_chat)
        send = CircleButton("send", "Send")
        send.set_kind("send", bubble_color(TUTOR_COLOR))
        send.clicked.connect(self.send_chat)
        row.addWidget(self.composer, 1)
        row.addWidget(send, 0, Qt.AlignmentFlag.AlignBottom)
        cv.addLayout(row)
        wrap.addWidget(card, 100)
        wrap.addStretch(1)
        v.addLayout(wrap)
        return w

    # ------------------------------------------------------------------ navigation
    def deck(self) -> dict | None:
        return study.get_deck(self.deck_id) if self.deck_id else None

    def refresh(self) -> None:
        decks = study.list_decks()
        if self.deck_id not in {d["id"] for d in decks}:
            self.deck_id = decks[0]["id"] if decks else None
            self.quiz = []
        self._fill_list(decks)
        self._update_status()
        if not decks:
            self.main_stack.setCurrentIndex(0)
            return
        self.main_stack.setCurrentIndex(1)
        self.show_tab(self.current_tab)

    def _fill_list(self, decks: list[dict]) -> None:
        clear_layout(self.list_box)
        for d in decks:
            r = study.readiness(d)
            dot = label(G["study"], "glyph")
            dot.setStyleSheet(f"color: {r['color']};")
            row = SidebarRow(d["id"], dot, d["name"])
            row.set_selected(d["id"] == self.deck_id)
            row.setToolTip(f"{d['name']} \u00b7 {r['status']} \u00b7 {r['pct']}%")
            row.clicked.connect(lambda i=d["id"]: self.select(i))
            row.context.connect(lambda pos, i=d["id"]: self._row_menu(i, pos))
            self.list_box.addWidget(row)
        deck = next((d for d in decks if d["id"] == self.deck_id), None)
        if deck:
            r = study.readiness(deck)
            self.title.setText(deck["name"])
            self.badge.setText(r["status"])
            self.badge.setStyleSheet(f"background: {r['color']}; color: #0A0A0A; font-weight: 600; "
                                     "padding: 3px 10px; border-radius: 10px;")

    def select(self, deck_id: str) -> None:
        if deck_id != self.deck_id:
            self.deck_id = deck_id
            self.quiz = []
            self.last_result = None
            self.set_ask_about(None)
        self.refresh()

    def _row_menu(self, deck_id: str, pos) -> None:
        menu = QMenu(self)
        menu.addAction("Rename\u2026", lambda: self._rename(deck_id))
        menu.addAction("Delete", lambda: self._delete(deck_id))
        menu.exec(pos)

    def _rename(self, deck_id: str) -> None:
        deck = study.get_deck(deck_id)
        if not deck:
            return
        name, ok = QInputDialog.getText(self, "Rename exam", "Name", text=deck["name"])
        if ok and name.strip():
            study.update_deck(deck_id, name=name.strip())
            self.refresh()

    def _delete(self, deck_id: str) -> None:
        deck = study.get_deck(deck_id)
        if deck and QMessageBox.question(self, "Delete exam", f"Delete {deck['name']} and its notes, chat and scores?") \
                == QMessageBox.StandardButton.Yes:
            study.delete_deck(deck_id)
            self.refresh()

    def show_tab(self, key: str) -> None:
        self.current_tab = key
        for k, b in self.tab_btns.items():
            b.setChecked(k == key)
        self.tabs.setCurrentIndex(list(self.tab_btns).index(key))
        deck = self.deck()
        if deck:
            {"chat": self.render_chat, "notes": self.render_notes, "quiz": self.render_quiz,
             "progress": self.render_progress}[key](deck)

    # ------------------------------------------------------------------ jobs
    def _start(self, kind: str, deck_id: str, first_status: str, work) -> bool:
        key = f"{deck_id}:{kind}"
        if key in self.jobs:
            return False
        if not hasattr(self, "_study_work"):
            self._study_work = {}
        self._study_work[key] = work
        self.jobs[key] = first_status
        self._update_status()

        def run() -> None:
            try:
                payload = work(lambda msg: self.status.emit(key, msg))
            except Exception as e:
                payload = {"error": str(e)}
            self.done.emit(kind, deck_id, payload)

        threading.Thread(target=run, daemon=True).start()
        return True

    def _on_status(self, key: str, msg: str) -> None:
        if key not in self.jobs:
            return
        self.jobs[key] = msg
        if key == f"{self.deck_id}:chat" and self.live_row is not None:
            self.live_row.set_text(f"*{msg}\u2026*")
        self._update_status()
        if key == f"{self.deck_id}:notes" and self.current_tab == "notes" and not (self.deck() or {}).get("sections"):
            self.render_notes(self.deck())

    def _on_chat_delta(self, deck_id: str, text: str) -> None:
        if deck_id == self.deck_id and self.current_tab == "chat" and self.live_row is not None:
            self.live_row.set_text(text)
            if self.chat.near_bottom():
                self.chat.scroll_to_bottom()

    def _update_status(self) -> None:
        msgs = [m for k, m in self.jobs.items()
                if (self.deck_id and k.startswith(f"{self.deck_id}:") and not k.endswith(":chat")) or k.startswith("new:")]
        text = " \u00b7 ".join(f"{m}\u2026" for m in msgs)
        self.status_lbl.setText(text)
        self.status_lbl.setVisible(bool(text))
        self.empty_status.setText(text)

    def _on_progress(self, deck_id: str) -> None:
        if deck_id == self.deck_id and self.current_tab == "notes":
            self.render_notes(self.deck())

    def _on_done(self, kind: str, deck_id: str, payload) -> None:
        self.jobs.pop(f"{deck_id}:{kind}", None)
        self._update_status()
        if isinstance(payload, dict) and payload.get("error"):
            if "No chat model is installed" in payload["error"]:
                import hw_setup
                model = hw_setup.recommend_model(hw_setup.detect_specs()).chat_model
                work = getattr(self, "_study_work", {}).get(f"{deck_id}:{kind}")
                if work and QMessageBox.question(self, "Install a model", f"Study needs a chat model. Download the recommended {model} for this PC and retry?") == QMessageBox.StandardButton.Yes:
                    def install_then_retry(status):
                        status(f"Downloading {model}")
                        hw_setup.pull_model(model, on_progress=lambda pct, msg: status(f"{msg} {pct}%" if pct >= 0 else msg))
                        return work(status)
                    self._start(kind, deck_id, "Preparing model", install_then_retry)
                return
            if kind == "chat":
                study.post_tutor_message(deck_id, f"\u26a0 Something went wrong: {payload['error']}")
            else:
                QMessageBox.warning(self, "Study", payload["error"])
        if kind == "create" and isinstance(payload, dict) and payload.get("id"):
            self.deck_id = payload["id"]
            self.current_tab = "notes"
            self.build_notes(payload["id"])
            self.refresh()
            return
        if deck_id != self.deck_id:
            self._fill_list(study.list_decks())
            return
        if kind == "quiz" and isinstance(payload, list) and payload:
            self._open_quiz(payload)
            return
        if kind == "chat" and isinstance(payload, dict) and payload.get("quiz"):
            self._open_quiz(payload["quiz"])
            return
        if kind == "teach":
            self.current_tab = "chat"
        self.refresh()

    # ------------------------------------------------------------------ new exam
    def new_exam(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("New exam")
        dlg.setMinimumWidth(480)
        v = QVBoxLayout(dlg)
        v.setSpacing(10)
        v.addWidget(label("Which exam are you preparing for?"))
        name_ed = QLineEdit()
        name_ed.setPlaceholderText("e.g. AWS Solutions Architect Associate, AP Biology, CompTIA Security+")
        v.addWidget(name_ed)
        paths: list[str] = []
        files_lbl = label("Add your own notes, slides or PDFs if you have them. Buddy also researches the exam online "
                          "and then writes your study notes, which takes a few minutes; you can chat meanwhile.",
                          "caption", wrap=True)
        v.addWidget(files_lbl)

        def pick() -> None:
            chosen, _ = QFileDialog.getOpenFileNames(dlg, "Add study files", str(Path.home()),
                                                     "Study files (*.pdf *.docx *.txt *.md);;All files (*.*)")
            if chosen:
                paths.extend(chosen)
                files_lbl.setText("Added: " + ", ".join(Path(p).name for p in paths))

        add = QPushButton("Add files\u2026")
        add.clicked.connect(pick)
        v.addWidget(add, 0, Qt.AlignmentFlag.AlignLeft)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(dlg.reject)
        go = QPushButton("Start")
        go.setObjectName("primary")
        go.clicked.connect(dlg.accept)
        row.addWidget(cancel)
        row.addWidget(go)
        v.addLayout(row)
        name_ed.returnPressed.connect(dlg.accept)
        if dlg.exec() != QDialog.DialogCode.Accepted or not name_ed.text().strip():
            return
        exam = name_ed.text().strip()
        self._start("create", "new", f"Finding the {exam} exam outline",
                    lambda status: study.create_exam_deck(exam, paths, on_status=status))

    def build_notes(self, deck_id: str) -> None:
        self._start("notes", deck_id, "Writing study notes",
                    lambda status: study.build_study_notes(deck_id, on_status=status,
                                                           on_progress=lambda: self.progress.emit(deck_id)) and None)
        if deck_id == self.deck_id and self.current_tab == "notes":
            self.render_notes(self.deck())

    # ------------------------------------------------------------------ chat tab
    def _row(self, m: dict) -> MessageRow:
        if m.get("role") == "user":
            return MessageRow("user", "You", "", "", m.get("content", ""), m.get("ts"), bubble=bubble_color(TUTOR_COLOR))
        return MessageRow("assistant", TUTOR_NAME, TUTOR_COLOR, TUTOR_LOOK, m.get("content", ""), m.get("ts"))

    def render_chat(self, deck: dict) -> None:
        self.chat.clear()
        self.live_row = None
        msgs = deck.get("chat") or []
        if not msgs:
            w = QWidget()
            v = QVBoxLayout(w)
            v.setContentsMargins(0, 40, 0, 0)
            v.setSpacing(14)
            v.addWidget(Mascot(TUTOR_LOOK, TUTOR_COLOR, 56), 0, Qt.AlignmentFlag.AlignHCenter)
            t = label(f"Study {deck['name']} with your tutor", "title")
            t.setAlignment(Qt.AlignmentFlag.AlignCenter)
            v.addWidget(t)
            grid = QGridLayout()
            grid.setSpacing(10)
            for i, (glyph, title, sub, prompt) in enumerate(SUGGESTIONS):
                card = SuggestionCard(glyph, title, sub)
                card.clicked.connect(lambda p=prompt: self.send_chat(p))
                grid.addWidget(card, i // 2, i % 2)
            v.addLayout(grid)
            self.chat.show_widget(w)
        else:
            for m in msgs[-80:]:
                self.chat.add(self._row(m), animate=False)
        key = f"{deck['id']}:chat"
        if key in self.jobs:
            self.live_row = self.chat.add(MessageRow("assistant", TUTOR_NAME, TUTOR_COLOR, TUTOR_LOOK, "", time.time()))
            self.live_row.set_text(f"*{self.jobs[key]}\u2026*")
        QTimer.singleShot(0, self.chat.scroll_to_bottom)

    def set_ask_about(self, q: dict | None) -> None:
        self.ask_about = q
        if q:
            self.about_lbl.setText("About: " + q["question"][:90] + ("\u2026" if len(q["question"]) > 90 else ""))
        self.about.setVisible(bool(q))

    def send_chat(self, text: str | None = None) -> None:
        text = (text if isinstance(text, str) else self.composer.toPlainText()).strip()
        deck_id = self.deck_id
        if not text or not deck_id or f"{deck_id}:chat" in self.jobs:
            return
        self.composer.clear()
        about = self.ask_about
        self.set_ask_about(None)
        if self.chat.empty:
            self.chat.clear()
        self.chat.add(self._row({"role": "user", "content": text, "ts": time.time()}))
        self._start("chat", deck_id, "Thinking", lambda status: study.tutor_chat(
            deck_id, text, about, on_status=status, on_progress=lambda: self.progress.emit(deck_id),
            on_delta=lambda value: self.chat_delta.emit(deck_id, value)))
        self.live_row = self.chat.add(MessageRow("assistant", TUTOR_NAME, TUTOR_COLOR, TUTOR_LOOK, "", time.time()))

    # ------------------------------------------------------------------ notes tab
    def _callout(self, key: str, items: list[str]) -> QFrame:
        name, fg, bg = CALLOUTS[key]
        f = QFrame()
        f.setObjectName("callout")
        f.setStyleSheet(f"QFrame#callout {{ background: {bg}; border-left: 3px solid {fg}; border-radius: 8px; }}")
        v = QVBoxLayout(f)
        v.setContentsMargins(12, 8, 12, 10)
        v.setSpacing(4)
        t = label(name)
        t.setStyleSheet(f"color: {fg}; font-weight: 600; font-size: 9.5pt; background: transparent;")
        v.addWidget(t)
        rows = "".join(f"<tr><td width='14' valign='top' style='color:{fg}'>\u2022</td>"
                       f"<td style='padding-bottom:3px'>{_inline(i)}</td></tr>" for i in items)
        v.addWidget(rich(f"<table cellspacing='0' cellpadding='0'>{rows}</table>", "10pt"))
        return f

    def _section_card(self, deck_id: str, s: dict) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        h = QHBoxLayout(card)
        h.setContentsMargins(20, 18, 16, 18)
        h.setSpacing(18)
        left = QVBoxLayout()
        left.setSpacing(10)
        t = label(s["title"], wrap=True)
        t.setStyleSheet("font-size: 12.5pt; font-weight: 600; background: transparent;")
        left.addWidget(t)
        left.addWidget(rich(render_md(s["content"])))
        for key in ("remember", "tips", "traps"):
            if s.get(key):
                left.addWidget(self._callout(key, s[key]))
        if s.get("covers"):
            left.addWidget(label("Covers: " + "; ".join(s["covers"]), "caption", wrap=True))
        left.addStretch(1)
        h.addLayout(left, 1)
        side = QWidget()
        side.setFixedWidth(290)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(8)
        sv.addWidget(group_label("Check yourself"))
        checks = s.get("checks") or []
        for c in checks[:4]:
            qc = QuestionCard(deck_id, c, compact=True)
            qc.answered.connect(lambda _ok: self._fill_list(study.list_decks()))
            sv.addWidget(qc)
        if not checks:
            sv.addWidget(label("No practice questions found for this part yet.", "caption", wrap=True))
        sv.addStretch(1)
        h.addWidget(side, 0)
        return card

    def render_notes(self, deck: dict | None) -> None:
        if not deck:
            return
        bar = self.notes_scroll.verticalScrollBar()
        keep = bar.value()
        clear_layout(self.notes_body)
        sections = deck.get("sections") or []
        key = f"{deck['id']}:notes"
        building = key in self.jobs
        card, cv = make_card()
        if building:
            card_row(cv, "Writing your study notes", label("Working", "caption"),
                     sub=f"{self.jobs[key]}\u2026 Sections appear here as they're written.", glyph="study")
        elif not sections:
            b = QPushButton("Write my study notes")
            b.setObjectName("primary")
            b.clicked.connect(lambda: self.build_notes(deck["id"]))
            card_row(cv, "Study notes", b, glyph="study",
                     sub="Buddy researches every exam objective online and writes notes with things to remember, exam "
                         "tips and traps, with practice questions it finds next to each part.")
        else:
            cov = deck.get("coverage") or {}
            missing = cov.get("missing") or []
            if cov.get("total"):
                title = f"Covers {cov['covered']} of {cov['total']} exam objectives"
                sub = ("Every objective in the exam outline has notes." if not missing else
                       "Not covered yet: " + "; ".join(m["objective"] for m in missing[:6]) + ("\u2026" if len(missing) > 6 else ""))
            else:
                title, sub = f"{len(sections)} sections", "Checked against the outline Buddy found for this exam."
            b = QPushButton("Fill gaps" if missing else "Rewrite notes")
            if missing:
                b.setObjectName("primary")
            b.clicked.connect(lambda: self.build_notes(deck["id"]))
            card_row(cv, title, b, sub=sub, glyph="study")
        self.notes_body.addWidget(card)
        if not sections:
            return

        outline = [t["name"] for t in deck.get("outline") or []]
        order = outline + [s["topic"] for s in sections if s["topic"] not in outline]
        topics = [t for i, t in enumerate(order) if t not in order[:i] and any(s["topic"] == t for s in sections)]
        weights = {t["name"]: t.get("weight", "") for t in deck.get("outline") or []}
        headers: dict[str, QWidget] = {}
        toc, tv = make_card()
        for t in topics:
            n = sum(1 for s in sections if s["topic"] == t)
            go = QPushButton("Go")
            go.clicked.connect(lambda _c=False, name=t: self._scroll_to(headers.get(name)))
            card_row(tv, t, go, sub=" \u00b7 ".join(x for x in (weights.get(t, ""), f"{n} section{'s' if n != 1 else ''}") if x))
        self.notes_body.addWidget(group_label("Contents"))
        self.notes_body.addWidget(toc)
        for t in topics:
            head = label(t)
            head.setStyleSheet("font-size: 15pt; font-weight: 600; padding-top: 14px;")
            headers[t] = head
            self.notes_body.addWidget(head)
            for s in sections:
                if s["topic"] == t:
                    self.notes_body.addWidget(self._section_card(deck["id"], s))
        QTimer.singleShot(0, lambda: bar.setValue(keep))

    def _scroll_to(self, w: QWidget | None) -> None:
        if w is not None:
            y = w.mapTo(self.notes_scroll.widget(), QPoint(0, 0)).y()
            self.notes_scroll.verticalScrollBar().setValue(max(0, y - 8))

    # ------------------------------------------------------------------ quiz tab
    def _open_quiz(self, questions: list[dict]) -> None:
        self.quiz, self.quiz_idx, self.quiz_score, self.quiz_answered, self.last_result = list(questions), 0, 0, 0, None
        self.current_tab = "quiz"
        self.refresh()

    def start_quiz(self, focus: list[str] | None, count: int) -> None:
        deck_id = self.deck_id
        if not deck_id:
            return
        what = ", ".join(focus) if focus else "your weak spots"
        self._start("quiz", deck_id, f"Writing a quiz on {what}", lambda status: study.generate_quiz(
            deck_id, count, focus, on_status=status) or {"error": "Couldn't write that quiz. Try again."})
        self.render_quiz(self.deck())

    def render_quiz(self, deck: dict | None) -> None:
        if not deck:
            return
        clear_layout(self.quiz_body)
        if self.quiz and self.quiz_idx < len(self.quiz):
            q = self.quiz[self.quiz_idx]
            head = QHBoxLayout()
            head.addWidget(label(f"Question {self.quiz_idx + 1} of {len(self.quiz)}  \u00b7  {q.get('topic', '')}", "caption"))
            head.addStretch(1)
            head.addWidget(label(f"Score {self.quiz_score}/{self.quiz_idx}", "caption"))
            ask = QPushButton("Ask the tutor")
            ask.clicked.connect(lambda: (self.set_ask_about(q), self.show_tab("chat"), self.composer.setFocus()))
            head.addWidget(ask)
            end = QPushButton("End quiz")
            end.clicked.connect(self._finish_quiz)
            head.addWidget(end)
            self.quiz_body.addLayout(head)
            card = QuestionCard(deck["id"], q)
            nxt = QPushButton("Next question" if self.quiz_idx + 1 < len(self.quiz) else "See results")
            nxt.setObjectName("primary")
            nxt.hide()

            def answered(ok: bool) -> None:
                self.quiz_score += 1 if ok else 0
                self.quiz_answered += 1
                nxt.show()
                self._fill_list(study.list_decks())

            def go_next() -> None:
                self.quiz_idx += 1
                if self.quiz_idx >= len(self.quiz):
                    self._finish_quiz()
                else:
                    self.render_quiz(self.deck())

            card.answered.connect(answered)
            nxt.clicked.connect(go_next)
            self.quiz_body.addWidget(card)
            row = QHBoxLayout()
            row.addStretch(1)
            row.addWidget(nxt)
            self.quiz_body.addLayout(row)
            return

        if self.last_result:
            score, total = self.last_result
            card, cv = make_card()
            card_row(cv, f"You got {score} of {total}", sub="Your topic scores are updated in Progress.", glyph="study")
            self.quiz_body.addWidget(card)
        key = f"{deck['id']}:quiz"
        if key in self.jobs:
            card, cv = make_card()
            card_row(cv, f"{self.jobs[key]}\u2026", glyph="study")
            self.quiz_body.addWidget(card)
            return
        card, cv = make_card()
        weak = QPushButton("Start")
        weak.setObjectName("primary")
        weak.clicked.connect(lambda: self.start_quiz(None, 6))
        card_row(cv, "Quiz my weak spots", weak, sub="6 questions on your lowest-scoring and untested topics.", glyph="study")
        full = QPushButton("Start")
        full.clicked.connect(lambda: self.start_quiz([t["name"] for t in deck.get("topics") or []], 12))
        card_row(cv, "Practice test", full, sub="12 questions across every topic.", glyph="pages")
        self.quiz_body.addWidget(card)
        self.quiz_body.addWidget(group_label("Quiz one topic"))
        tcard, tv = make_card()
        for t in deck.get("topics") or []:
            b = QPushButton("Quiz")
            b.clicked.connect(lambda _c=False, name=t["name"]: self.start_quiz([name], 5))
            card_row(tv, t["name"], b, sub=self._mastery_text(t))
        self.quiz_body.addWidget(tcard)

    def _finish_quiz(self) -> None:
        self.last_result = (self.quiz_score, self.quiz_answered) if self.quiz_answered else None
        self.quiz, self.quiz_idx = [], 0
        self.refresh()

    # ------------------------------------------------------------------ progress tab
    @staticmethod
    def _mastery_text(t: dict) -> str:
        a, c = int(t.get("attempts", 0)), int(t.get("correct", 0))
        return "Not tested yet" if not a else f"{round(100 * c / a)}% \u00b7 {c} of {a} right"

    def render_progress(self, deck: dict | None) -> None:
        if not deck:
            return
        clear_layout(self.progress_body)
        r = study.readiness(deck)
        card = QFrame()
        card.setObjectName("card")
        v = QVBoxLayout(card)
        v.setContentsMargins(20, 18, 20, 18)
        v.setSpacing(6)
        big = label(r["status"])
        big.setStyleSheet(f"color: {r['color']}; font-size: 17pt; font-weight: 700;")
        v.addWidget(big)
        v.addWidget(label(r["note"], wrap=True))
        cov = deck.get("coverage") or {}
        if cov.get("total"):
            v.addWidget(label(f"Study notes cover {cov['covered']} of {cov['total']} exam objectives.", "caption"))
        row = QHBoxLayout()
        teach = QPushButton("Teach my weak spots")
        teach.setObjectName("primary")
        teach.clicked.connect(self.teach)
        quiz = QPushButton("Quiz my weak spots")
        quiz.clicked.connect(lambda: self.start_quiz(None, 6))
        row.addWidget(teach)
        row.addWidget(quiz)
        row.addStretch(1)
        v.addSpacing(6)
        v.addLayout(row)
        self.progress_body.addWidget(card)
        if f"{deck['id']}:teach" in self.jobs:
            self.progress_body.addWidget(label(f"{self.jobs[deck['id'] + ':teach']}\u2026", "caption"))

        self.progress_body.addWidget(group_label("Topics"))
        tcard, tv = make_card()
        for t in deck.get("topics") or []:
            a, c = int(t.get("attempts", 0)), int(t.get("correct", 0))
            pct = round(100 * c / a) if a else 0
            col = "#9A9A9A" if not a else "#30D158" if pct >= 80 and a >= 3 else "#F5A03C" if pct >= 60 else "#FF453A"
            pill = label(self._mastery_text(t))
            pill.setStyleSheet(f"color: {col}; font-weight: 600;")
            card_row(tv, t["name"], pill, sub=t.get("summary", ""))
        self.progress_body.addWidget(tcard)

        sources = list(dict.fromkeys(
            [s for s in deck.get("sources") or [] if s.startswith("http")]
            + [u for sec in deck.get("sections") or [] for u in sec.get("sources") or []]
            + [c["source"] for sec in deck.get("sections") or [] for c in sec.get("checks") or []
               if c.get("kind") == "online" and c.get("source", "").startswith("http")]))
        if sources:
            self.progress_body.addWidget(group_label("Where the material came from"))
            links = "<br>".join(f"<a style='color:#459FFE; text-decoration:none' href='{u}'>{host(u)}</a>"
                                f" <span style='color:#6E6E6E'>{u[len(host(u)) + 8:][:70]}</span>" for u in sources[:30])
            box, bv = make_card()
            lbl = rich(links, "9.5pt")
            lbl.setContentsMargins(14, 10, 14, 10)
            bv.addWidget(lbl)
            self.progress_body.addWidget(box)

    def teach(self) -> None:
        deck_id = self.deck_id
        if not deck_id:
            return

        def work(status):
            status("Writing a lesson on your weak spots")
            study.post_tutor_message(deck_id, study.teach_weak_spots(study.get_deck(deck_id)))

        self._start("teach", deck_id, "Writing a lesson on your weak spots", work)
        self.render_progress(self.deck())
