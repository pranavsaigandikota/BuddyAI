"""Async orchestrator: context builder, streaming VLM turns, anti-loop guard, bounded tools.

Turn flow
  utterance -> retrieve top-3 memories + live workspace -> (attach screen/camera only if
  the request is visual) -> stream from Ollama -> sentences to TTS as they complete
  -> up to 3 tool calls -> history keeps *text only* -> background fact learner.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
import threading
import time

from config import ANTILOOP, ASSISTANT_NAME, LLM, PERCEPTION
from actions_mcp import explicit_action_request
from core import Status, bus, settings, state
from ollama_client import OllamaClient

log = logging.getLogger("jarvis.brain")

SYSTEM_PROMPT = f"""You are {ASSISTANT_NAME}, the user's local AI co-pilot running on their Windows PC. You hear them, see their screen and (when it's on) their webcam, remember what matters, and can act on the PC with tools.

Voice: everything you write is spoken aloud. Answer in 1-3 short, natural sentences. No markdown, bullet lists, headings or emojis unless asked. Be direct, calm and a little dry-witted; never gush, never restate the question, never repeat what you said earlier.

Grounding: live evidence (attached images, the workspace block) outranks memory. Memories are background hints that may be stale: use them only when they clearly fit, never link what's on screen to a remembered project unless the evidence shows it, and always defer to what the user says now. If something is ambiguous, ask one short question.

Memory: facts are learned automatically in the background. Never write memory notes like "User prefers..." in your reply. Call update_user_memory only when the user explicitly asks you to remember something.

Helping with work: when asked to continue, fix, explain or write something, look first (continue_or_edit_work read_selection/read_active_file, or inspect_screen_region), then act (insert_text, write_file, pc_automation). Never claim you did something a tool didn't confirm. Don't read code aloud; say what you changed. Ask before anything destructive, sending messages, or closing apps.

Video requests: use local_video to render the story or look up its job. Pass the user's creative direction in story. Use town for an original blocky skit or cinematic for other visual stories. Give the job ID when queued and the file path when complete.

Only act on the PC when the user clearly asked for that action. Speech recognition sometimes catches fragments of the user talking to someone else: if a message is short, unclear or doesn't make sense as a request, don't use tools, just ask briefly (or say nothing useful beyond "Sorry?"). Never type the user's words into a window unless they asked you to type or write them.

Camera events: messages starting with [Gesture] or [Presence] are things you saw, not words the user said. React like a person would: one short, warm line (greet them, or ask if they need anything, referencing what they're doing if useful). Don't describe the camera or the event itself.

Agent team: for research, comparisons, checking email or calendars, or anything that takes several clicks or steps on websites or apps, call computer_task once with the full goal, then say one short line like "On it." Your agents work in the background (invisible browsers, in parallel) while the user keeps working, and you report when they're done. Up to 3 jobs can run at once; when the user asks for something else meanwhile, just start another computer_task. They look up how to do unfamiliar things online by themselves. "Stop the X job" -> agent_jobs stop. The team has roles (web researchers, a writer that saves drafts/reports/specs to the user's JARVIS workspace, a reviewer), knows Gmail, Calendar, Drive, Docs, YouTube and Maps, and can follow skills the user taught.
Routines: for anything recurring or proactive ("every morning brief me", "tell me if ETH drops below 1300", "check my calendar before meetings") use routines create (kind brief/watch/task, a schedule like "weekdays at 8:30" or "every 30 minutes from 9am to 6pm", and alert_if for watches). "Watch how I do this" / "learn this" -> teach start; "done teaching" -> teach stop.

Hard rule (the user's own words: "don't ever purchase or send emails"): you and your agents never send, reply to, or forward emails or messages, never buy, order, pay, book or add to cart, never post, share, delete, or accept/decline invites, and never do anything else that affects other people. You read, research, summarise, prioritise and draft. If asked to send something, write the draft in your answer (or into a file) so the user can send it themselves.

Tools: at most {ANTILOOP.max_tool_calls_per_turn} tool calls per request. If a task needs more, summarise what's done and ask whether to continue."""

SCREEN_HINT = re.compile(
    r"\b(screen|monitor|look(ing)? at|see (this|that|it)|what('?s| is) (this|that|on)|read (this|that|it)|this (error|code|file|"
    r"function|page|window|tab|message|line|bug|output)|the (error|traceback|terminal|output)|traceback|exception|"
    r"fix (this|it|that)|continue (this|it|where)|finish (this|it)|explain (this|that)|my code|highlighted|selected|"
    r"what am i (doing|looking)|help (me )?with (this|that))\b",
    re.I,
)
CAMERA_HINT = re.compile(
    r"\b(camera|webcam|holding|in my hands?|look at me|see me|my (hand|desk|face|room|shirt)|on (my|the) desk|"
    r"this (board|chip|circuit|part|thing|object|component|wire|sensor|device|tool|book|note)|what am i holding|"
    r"solder|breadboard|wearing|behind me|in front of me)\b",
    re.I,
)
SENTENCE_END = re.compile(r"([.!?\u2026]+[\"')\]]?)(\s+)")
MEMORY_NOTE = re.compile(r"^(the )?user(['\u2019]s)?\s+(is|has|prefers|likes|uses|switched|wants|works|now|project|robot|was)\b", re.I)
_CLAIM = re.compile(
    r"\b(opening|opened|is (now )?open|now open|playing|launch(ed|ing)|lowered|raised|increased|decreased|"
    r"turn(ed|ing) (it )?(up|down|on|off)|set (it |the volume |volume )?(to|at)|volume('s| is) (now )?(at|up|down)|"
    r"done|switch(ed|ing)|clos(ed|ing)|search(ed|ing)|typ(ed|ing)|pressed|muted|unmuted|paused|skipp(ed|ing)|"
    r"started|saved|on it|"
    r"i('ll| will| am going to|'m going to) (now )?(open|play|set|turn|search|launch|start|go|put|change|type|close|do)|"
    r"let me (open|play|set|turn|search|launch|start|do|get)|(give|bear with) me a (moment|sec)|one (moment|sec))\b",
    re.I,
)


def claims_action(content: str) -> bool:
    """A statement (not a question) saying something was done."""
    return any(_CLAIM.search(s) and not s.rstrip().endswith("?") for s in re.split(r"(?<=[.!?])\s+", content.strip()))


STOP_TASK = re.compile(
    r"(please |ok(ay)?,? |jarvis,? )?(stop|cancel|abort|halt|enough|that'?s enough|never ?mind|hands off)"
    r"( it| that| this| the task| now| please)*[.!]*",
    re.I,
)
ERROR_WORDS = re.compile(r"\b(error|exception|traceback|failed|failure|warning)\b", re.I)


def similarity(a: str, b: str) -> float:
    a, b = re.sub(r"\W+", " ", a.lower()).strip(), re.sub(r"\W+", " ", b.lower()).strip()
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


class SentenceStreamer:
    """Turns a token stream into speakable chunks; first chunk is cut early for latency."""

    def __init__(self) -> None:
        self.buf = ""
        self.emitted = 0

    def feed(self, text: str) -> list[str]:
        self.buf += text
        out: list[str] = []
        while True:
            m = SENTENCE_END.search(self.buf)
            cut = m.end(1) if m else -1
            if cut < 0 and "\n" in self.buf:
                cut = self.buf.index("\n")
            if cut < 0 and self.emitted == 0 and len(self.buf) > 70:
                c = self.buf.rfind(", ", 30)
                cut = c + 1 if c > 0 else -1
            if cut < 0 and len(self.buf) > 220:
                c = self.buf.rfind(" ", 0, 200)
                cut = c if c > 0 else 200
            if cut < 0:
                break
            piece, self.buf = self.buf[:cut].strip(), self.buf[cut:].lstrip()
            if len(piece) < 12 and self.buf and self.emitted == 0 and not m:
                self.buf = piece + " " + self.buf
                break
            if piece:
                out.append(piece)
                self.emitted += 1
        return out

    def flush(self) -> list[str]:
        piece, self.buf = self.buf.strip(), ""
        return [piece] if piece else []


class Brain:
    def __init__(self, client: OllamaClient, perception, memory, actions, speaker) -> None:
        self.client = client
        self.perception = perception
        self.memory = memory
        self.actions = actions
        self.speaker = speaker
        self.history: list[dict] = []
        self.recent_replies: list[str] = []
        self.idle = asyncio.Event()
        self.idle.set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._ambient: asyncio.Task | None = None
        self._repeat_note = ""
        self.agent = None  # ComputerAgent
        self.pending_alerts: list[str] = []  # routine alerts not spoken yet (quiet hours, user away)

    # ---------------------------------------------------------------- entry points (thread-safe)
    def submit(self, text: str, source: str = "voice") -> None:
        assert self.loop is not None
        asyncio.run_coroutine_threadsafe(self._start_turn(text, source), self.loop)

    def interrupt(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self._cancel_all)

    def _cancel_all(self) -> None:
        for t in (self._task, self._ambient):
            if t and not t.done():
                t.cancel()

    def reset_conversation(self) -> None:
        self.history.clear()
        self.recent_replies.clear()
        bus.emit("toast", "Conversation context cleared (long-term memory kept).")

    async def on_gesture(self, kind: str, frame, away_s: float = 0.0) -> None:
        """Wave / return-to-desk -> a short spoken check-in, only when nothing else is going on."""
        if not settings.camera_enabled or not self.idle.is_set() or self.speaker.busy:
            return
        if self.agent and self.agent.running:
            return
        if state.status not in (Status.IDLE, Status.LISTENING):
            return
        if kind == "wave":
            if PERCEPTION.wave_confirm_with_vlm:
                from perception import to_b64_jpeg

                img = await asyncio.to_thread(to_b64_jpeg, frame, 80, 512)
                try:
                    ans = await self.client.describe_image(
                        img, "Is a person in this image waving or raising a hand toward the camera? Answer only yes or no.", 3
                    )
                except Exception as e:
                    log.debug("wave confirm failed: %s", e)
                    return
                if not ans.strip().lower().startswith("y"):
                    log.info("wave candidate rejected by VLM (%r)", ans)
                    return
            text = "[Gesture] The user just waved at you through the webcam."
        else:
            text = f"[Presence] The user just came back to the desk after about {int(away_s / 60)} minutes away."
        log.info("camera event -> %s", text)
        bus.emit("wake", kind)
        await self._start_turn(text, "camera")

    async def _start_turn(self, text: str, source: str) -> None:
        self._cancel_all()
        self.speaker.stop()
        if self._task:
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = asyncio.create_task(self._turn(text, source))

    # ---------------------------------------------------------------- context
    # The system prompt (and tool schemas after it) never change, so Ollama reuses their KV cache
    # every turn; everything dynamic rides on the current user message instead.
    SYSTEM = {"role": "system", "content": SYSTEM_PROMPT}

    def _context_block(self, ws_text: str, memories: list, directive: str = "") -> str:
        parts = ["<context>", "Live workspace:\n" + ws_text]
        if memories:
            parts.append("Possibly relevant memories (background only):\n" + "\n".join(f"- {m.fmt()}" for m in memories))
        if not settings.camera_enabled:
            parts.append("The user turned the camera off; don't ask to see them.")
        if self.pending_alerts:
            parts.append(
                "Alerts from your routines the user hasn't heard yet (mention them in one short sentence first, then "
                "answer): " + " | ".join(self.pending_alerts[-5:])
            )
            self.pending_alerts.clear()
        if self.agent and self.agent.running:
            parts.append(
                f"Your agent team is working in the background: {self.agent.describe()}. Each job reports when "
                "finished. A new, different request can be started with computer_task; it runs alongside. Never "
                "restart a job that's already running. To list or stop jobs use agent_jobs."
            )
        if self._repeat_note:
            parts.append(self._repeat_note)
        if directive:
            parts.append(directive)
        parts.append("</context>")
        return "\n".join(parts)

    async def _visuals(self, text: str) -> tuple[list[str], str]:
        imgs, notes = [], []
        if settings.screen_enabled and SCREEN_HINT.search(text):
            img = await asyncio.to_thread(self.perception.screen_b64, "active_window", PERCEPTION.screen_capture_max_side)
            if img:
                imgs.append(img)
                notes.append("screenshot of the active window")
        if settings.camera_enabled and CAMERA_HINT.search(text):
            img = await asyncio.to_thread(self.perception.camera_b64, None)
            if img:
                imgs.append(img)
                notes.append("current webcam frame")
        return imgs, " and ".join(notes)

    # ---------------------------------------------------------------- one turn
    async def _turn(self, text: str, source: str) -> None:
        self.idle.clear()
        self.memory.preempt()
        state.last_interaction = time.time()
        state.set_status(Status.THINKING)
        bus.emit("user_text", text)
        t0 = time.perf_counter()
        turn_id = self.speaker.begin_turn()
        reply = ""
        try:
            ws = self.perception.snapshot()
            try:
                memories = await asyncio.wait_for(self.memory.retrieve(text), timeout=2.0)
            except Exception as e:
                log.warning("memory retrieval skipped: %s", e)
                memories = []
            bus.emit("memories", [m.fmt() for m in memories])
            images, img_note = await self._visuals(text)

            user_text = text + (f"\n[Attached: {img_note}]" if img_note else "")
            directive = ""
            tool_calls_used = 0
            resamples = 0
            msgs_tail: list[dict] = []

            forced = False
            while True:
                nudge = (
                    "\n\n(System: you have NOT called a tool, so nothing happened. Respond with a tool call now, e.g. "
                    "pc_automation or computer_task. No text.)" if forced else ""
                )
                user_msg: dict = {"role": "user", "content": self._context_block(ws.to_prompt(), memories, directive) + "\n\n" + user_text + nudge}
                if images:
                    user_msg["images"] = images
                messages = [self.SYSTEM, *self.history, user_msg, *msgs_tail]
                allow_tools = tool_calls_used < ANTILOOP.max_tool_calls_per_turn
                # Action requests: hold speech until we know a tool really ran, so a made-up
                # "Done, volume's at 40" is never spoken.
                hold = source != "camera" and tool_calls_used == 0 and explicit_action_request(text)
                content, calls, repeated = await self._generate(
                    messages, allow_tools, turn_id,
                    gate=(not msgs_tail and not hold and resamples < ANTILOOP.max_resamples), t0=t0, hold=hold,
                    temperature=0.1 if forced else None,
                )
                if hold and not calls:
                    if claims_action(content) and not forced:
                        forced = True
                        log.info("anti-hallucination: %r claims an action but no tool ran; retrying", content[:80])
                        bus.emit("reply_reset", None)
                        continue
                    if claims_action(content):
                        content = "I didn't actually manage to do that. Want me to take control and try it step by step?"
                    self._speak_now(content, turn_id)
                if repeated:
                    resamples += 1
                    log.info("anti-loop: first sentence too similar to a previous reply; re-sampling")
                    directive = (
                        "Your draft repeated an earlier reply. Say something different: rephrase, add new information, "
                        "or ask what specifically they need."
                    )
                    continue
                reply += (" " if reply and content else "") + content
                if not calls:
                    break
                msgs_tail.append({"role": "assistant", "content": content, "tool_calls": calls})
                for call in calls:
                    fn = call.get("function", {})
                    name = fn.get("name", "")
                    if tool_calls_used >= ANTILOOP.max_tool_calls_per_turn:
                        result = "Skipped: tool budget for this request is used up."
                    elif name == "computer_task" and any(
                        (m.get("tool_name") == "computer_task") for m in msgs_tail if m.get("role") == "tool"
                    ):
                        result = "Skipped: the agent team is already on it from your earlier call. Just say 'On it.'"
                    else:
                        tool_calls_used += 1
                        result = await self.actions.call(name, fn.get("arguments"), user_text=text)
                    msgs_tail.append({"role": "tool", "tool_name": name, "content": result[: ANTILOOP.tool_result_max_chars]})
                if tool_calls_used >= ANTILOOP.max_tool_calls_per_turn:
                    msgs_tail.append({
                        "role": "system",
                        "content": "Tool budget used. Don't call tools. In 1-2 sentences say what was done and what's left, then ask whether to continue.",
                    })
                state.set_status(Status.THINKING)

            reply = "\n".join(l for l in reply.splitlines() if not MEMORY_NOTE.match(l.strip())).strip() or "Done."
            self._remember_reply(reply)
            hist_user = text + (f" [{img_note} was shown]" if img_note else "")
            self.history += [{"role": "user", "content": hist_user}, {"role": "assistant", "content": reply}]
            self.history = self.history[-2 * ANTILOOP.history_turns :]
            bus.emit("reply_done", reply)
            if source != "camera":
                self.memory.queue_turn(text, reply, ws.window.describe())
            log.info("turn done in %.2fs: %r", time.perf_counter() - t0, reply[:120])
        except asyncio.CancelledError:
            if reply:
                self.history += [{"role": "user", "content": text}, {"role": "assistant", "content": reply + " [interrupted]"}]
                self.history = self.history[-2 * ANTILOOP.history_turns :]
            bus.emit("reply_done", None)
            raise
        except Exception as e:
            log.exception("turn failed")
            bus.emit("reply_done", f"Error: {e}")
            self.speaker.say("Sorry, something went wrong on my side.", turn_id)
        finally:
            self.speaker.end_turn(turn_id)
            self.idle.set()
            state.last_interaction = time.time()
            if not self.speaker.busy and state.status not in (Status.LISTENING, Status.TRANSCRIBING):
                state.set_status(Status.IDLE)

    def _speak_now(self, content: str, turn_id: int) -> None:
        streamer = SentenceStreamer()
        for p in streamer.feed(content) + streamer.flush():
            if not MEMORY_NOTE.match(p):
                self.speaker.say(p, turn_id)

    async def _generate(self, messages, allow_tools, turn_id, gate, t0, hold=False, temperature=None) -> tuple[str, list, bool]:
        streamer = SentenceStreamer()
        content = ""
        calls: list = []
        first_emitted = False
        tools = self.actions.schemas if allow_tools else None
        resampling = any("repeated an earlier" in (m.get("content") or "") for m in messages[-3:])
        options = {"temperature": temperature if temperature is not None else min(1.0, LLM.temperature + (0.15 if resampling else 0.0))}

        def emit(pieces: list[str]) -> bool:
            nonlocal first_emitted
            if hold:
                return False
            for p in pieces:
                if MEMORY_NOTE.match(p):
                    continue
                if not first_emitted:
                    if gate and any(similarity(p, r[: len(p) + 20]) > ANTILOOP.similarity_threshold for r in self.recent_replies) and len(p) > 20:
                        return True
                    first_emitted = True
                    log.info("first sentence at %.0f ms", (time.perf_counter() - t0) * 1000)
                self.speaker.say(p, turn_id)
            return False

        async for chunk in self.client.chat_stream(messages, tools=tools, options=options):
            msg = chunk.get("message") or {}
            if msg.get("tool_calls"):
                calls.extend(msg["tool_calls"])
            delta = msg.get("content") or ""
            if delta:
                content += delta
                bus.emit("reply_delta", delta)
                if emit(streamer.feed(delta)):
                    bus.emit("reply_reset", None)
                    return "", [], True
            if chunk.get("done"):
                break
        if emit(streamer.flush()):
            bus.emit("reply_reset", None)
            return "", [], True
        if not calls and gate and self.recent_replies and similarity(content, self.recent_replies[-1]) > ANTILOOP.similarity_threshold:
            self._repeat_note = "Note: your last reply closely repeated an earlier one; vary your wording and move the conversation forward."
        return content.strip(), calls, False

    async def prime(self) -> None:
        """Pre-fill Ollama's prompt cache with the system prompt + tool schemas so turn one is fast."""
        await self.client.chat(
            [self.SYSTEM, {"role": "user", "content": "ping"}],
            options={"num_predict": 1},
            tools=self.actions.schemas,
        )

    def announce(self, text: str) -> None:
        """Speak one line outside a conversation turn (approval questions, reminders)."""
        bus.emit("reply_done", text)
        turn = self.speaker.begin_turn()
        self.speaker.say(text, turn)
        self.speaker.end_turn(turn)

    async def deliver_alert(self, title: str, text: str) -> None:
        """A routine's alert, spoken between conversation turns."""
        await self.idle.wait()
        self.history += [
            {"role": "user", "content": f"(proactive alert from your routine '{title}')"},
            {"role": "assistant", "content": text},
        ]
        self.history = self.history[-2 * ANTILOOP.history_turns :]
        bus.emit("user_text", f"[Alert] {title}")
        self.announce(text)

    # ---------------------------------------------------------------- computer-use reports
    def on_task_finished(self, result, goal: str) -> None:
        asyncio.get_running_loop().create_task(self._report_task(result, goal))

    async def _report_task(self, result, goal: str) -> None:
        bus.emit("agent_result", {"status": result.status, "summary": result.summary, "steps": len(result.steps)})
        if result.status == "stopped" and result.summary == "Stopped.":
            text = ""  # the user stopped it; the stop sound is enough
        else:
            text = result.summary
        await self.idle.wait()  # never talk over a conversation turn
        self.history += [
            {"role": "user", "content": f"(background computer task {result.status} after {len(result.steps)} steps: {goal})"},
            {"role": "assistant", "content": text or "Stopped."},
        ]
        self.history = self.history[-2 * ANTILOOP.history_turns :]
        if text:
            bus.emit("user_text", f"[Task] {goal}")
            bus.emit("reply_done", text)
            turn = self.speaker.begin_turn()
            self.speaker.say(text, turn)
            self.speaker.end_turn(turn)
        if not self.speaker.busy:
            state.set_status(Status.IDLE)
            if self.agent and self.agent.running:
                self.agent._publish()  # other jobs are still working

    def _remember_reply(self, reply: str) -> None:
        self.recent_replies = (self.recent_replies + [reply])[-3:]
        if self._repeat_note and len(self.recent_replies) >= 2 and similarity(reply, self.recent_replies[-2]) < 0.5:
            self._repeat_note = ""

    # ---------------------------------------------------------------- ambient observer
    async def ambient_loop(self) -> None:
        """Cheap background glimpses (one short VLM call) only when idle and something changed."""
        while True:
            await asyncio.sleep(5)
            if not PERCEPTION.ambient_enabled or not self.idle.is_set() or self.speaker.busy:
                continue
            now = time.time()
            if now - state.last_interaction < PERCEPTION.ambient_idle_s or state.status != Status.IDLE:
                continue
            p = self.perception
            try:
                if (
                    settings.screen_enabled and p.screen.changed_since_note
                    and now - p.screen_note_t >= PERCEPTION.ambient_screen_every_s and now - p.screen.last_change > 3
                ):
                    img = await asyncio.to_thread(p.screen_b64, "active_window", 1024)
                    if img:
                        self._ambient = asyncio.create_task(self.client.describe_image(
                            img, "In one sentence (max 25 words): what is the user doing right now? Name the app, file or page, and any visible error.", 60))
                        note = await self._ambient
                        p.set_screen_note(note)
                        if ERROR_WORDS.search(note):
                            bus.emit("hint", "I can see an error on screen. Say \"Hey Jarvis, help with this error\".")
                elif (
                    settings.camera_enabled and p.camera.opened and p.camera.changed_since_note and p.camera.user_present
                    and now - p.camera_note_t >= PERCEPTION.ambient_camera_every_s
                ):
                    img = await asyncio.to_thread(p.camera_b64, 512)
                    if img:
                        self._ambient = asyncio.create_task(self.client.describe_image(
                            img, "In one sentence (max 20 words): what is the person physically doing or holding? Ignore the background.", 50))
                        p.set_camera_note(await self._ambient)
            except asyncio.CancelledError:
                if self._ambient and self._ambient.cancelled():
                    continue  # glimpse cancelled because the user started talking
                raise
            except Exception as e:
                log.debug("ambient glimpse failed: %s", e)
            finally:
                self._ambient = None


# ============================================================================ runtime wiring
class Jarvis:
    """Owns every subsystem; runs asyncio in a background thread so the HUD stays responsive."""

    def __init__(self) -> None:
        from actions_mcp import ActionEngine
        from audio_io import AudioIO
        from memory_engine import MemoryEngine
        from perception import Perception

        self.loop = asyncio.new_event_loop()
        self.client = OllamaClient()
        self.perception = Perception()
        self.memory = MemoryEngine(self.client)
        self.actions = ActionEngine(self.perception, self.memory, self.client)
        self.audio = AudioIO(on_utterance=self._on_utterance)
        self.brain = Brain(self.client, self.perception, self.memory, self.actions, self.audio.speaker)
        self.brain.loop = self.loop
        from computer_use import ComputerAgent
        from swarm import Swarm

        desktop = ComputerAgent(self.client, self.perception, self.memory, self.actions._pc_sync)
        self.agent = Swarm(self.client, desktop)  # plans the work and runs web/desktop sub-agents in parallel
        self.agent.loop = self.loop
        self.agent.on_finished = self.brain.on_task_finished
        self.actions.agent = self.brain.agent = self.agent
        from routines import Scheduler
        from teach import Teacher

        self.routines = Scheduler(self.agent, self.agent.client, self.alert)  # scheduled briefs, watches, alerts
        self.teacher = Teacher(self.agent, self.agent.client, self.alert)     # "watch me do it once" -> skill
        self.actions.routines, self.actions.teacher = self.routines, self.teacher
        from sfx import SoundFX

        self.sfx = SoundFX(self.audio.speaker)
        from light import LightSync

        self.light = LightSync(self.audio.speaker, self.audio.listener)
        self.actions.light = self.light
        self.light.start()
        self.ready = threading.Event()
        bus.on("barge_in", lambda _: self.brain.interrupt())
        bus.on("wake", lambda _: self.brain.interrupt() if self.brain._ambient else None)
        bus.on("speech_started", self._on_speech_started)
        bus.on("speech_done", self._on_speech_done)
        bus.on("gesture", self._on_gesture)

    def _on_utterance(self, text: str) -> None:
        if self.agent.running and STOP_TASK.fullmatch(text.strip()):
            self.stop()
            return
        self.brain.submit(text, "voice")

    def _on_gesture(self, g: dict) -> None:
        if self.ready.is_set():
            asyncio.run_coroutine_threadsafe(
                self.brain.on_gesture(g["kind"], g["frame"], g.get("away_s", 0.0)), self.loop
            )

    def _on_speech_started(self, _) -> None:
        if not self.brain.idle.is_set() or self.audio.speaker._pending:
            state.set_status(Status.SPEAKING)

    def _on_speech_done(self, _) -> None:
        if self.brain.idle.is_set() and state.status == Status.SPEAKING:
            state.set_status(Status.LISTENING if settings.mic_enabled else Status.IDLE)

    def start(self) -> None:
        threading.Thread(target=self._run_loop, name="asyncio", daemon=True).start()
        self.perception.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._main())

    async def _main(self) -> None:
        state.set_status(Status.BOOTING, "starting")
        audio_boot = asyncio.create_task(asyncio.to_thread(self._load_audio))
        try:
            bus.emit("boot", "Connecting to Ollama...")
            ver = await self.client.version()
            model = await self.client.resolve_model()
            bus.emit("boot", f"Loading {model} into VRAM (Ollama {ver})...")
            t0 = time.perf_counter()
            await self.client.warm_up()
            await self.brain.prime()
            log.info("LLM %s warm in %.1fs", model, time.perf_counter() - t0)
        except Exception as e:
            log.exception("Ollama unavailable")
            bus.emit("toast", f"Ollama problem: {e}")
            state.set_status(Status.ERROR, "Ollama not reachable - is it running?")
        try:
            await audio_boot
        except Exception as e:
            log.exception("audio boot failed")
            bus.emit("toast", f"Audio failed to start: {e}")
        asyncio.create_task(self.memory.run_learner(self.brain.idle))
        asyncio.create_task(self.brain.ambient_loop())
        asyncio.create_task(self.routines.loop())
        stats = self.memory.stats()
        bus.emit("memory_stats", stats)
        self.ready.set()
        if state.status != Status.ERROR:
            state.set_status(Status.IDLE)
        bus.emit("boot_done", {"model": self.client.model, "voice": self.audio.speaker.engine_name, **stats})
        await asyncio.Event().wait()

    def _load_audio(self) -> None:
        self.audio.load()

    # ---------------------------------------------------------------- HUD controls
    def send_text(self, text: str) -> None:
        text = text.strip()
        if self.agent.running and STOP_TASK.fullmatch(text):
            self.stop()
        elif text:
            self.brain.submit(text, "text")

    def stop(self) -> None:
        self.audio.speaker.stop()
        self.brain.interrupt()
        self.loop.call_soon_threadsafe(self.agent.cancel)
        bus.emit("stopped", None)
        state.set_status(Status.IDLE, "stopped")

    def alert(self, title: str, text: str, speak: bool = True) -> None:
        """Proactive alert from a routine or the agents: spoken if the user is around (not in quiet hours),
        otherwise a tray notification and JARVIS mentions it the next time they talk."""
        from computer_use import _ms_since_input
        from routines import in_quiet_hours
        from swarm import WORKSPACE

        log.info("alert [%s]: %s", title, text)
        bus.emit("alert", {"title": title, "text": text})
        try:
            WORKSPACE.mkdir(parents=True, exist_ok=True)
            with (WORKSPACE / "alerts.md").open("a", encoding="utf-8") as f:
                f.write(f"- {time.strftime('%Y-%m-%d %H:%M')} **{title}**: {text}\n")
        except Exception:
            pass
        cam = self.perception.camera.user_present if settings.camera_enabled else None
        around = cam if cam is not None else _ms_since_input() < 10 * 60 * 1000
        if speak and settings.tts_enabled and around and not in_quiet_hours():
            asyncio.run_coroutine_threadsafe(self.brain.deliver_alert(title, text), self.loop)
        elif speak:
            self.brain.pending_alerts.append(f"{title}: {text}")

    def routine_cmd(self, action: str, name: str) -> None:
        """Tray menu -> scheduler (runs on the event loop)."""
        def run() -> None:
            r = self.routines
            msg = r.run_now(name) if action == "run" else r.set_enabled(name, action == "resume")
            bus.emit("hint", msg)
        self.loop.call_soon_threadsafe(run)

    def teach_cmd(self, action: str) -> None:
        async def run() -> None:
            msg = await (self.teacher.start() if action == "start" else self.teacher.finish(cancel=action == "cancel"))
            bus.emit("hint", msg)
            if action == "stop":
                self.brain.announce(msg)
        asyncio.run_coroutine_threadsafe(run(), self.loop)

    def stop_job(self, job_id: int | None) -> None:
        """Stop one agent job (or all with None) without interrupting the conversation."""
        self.loop.call_soon_threadsafe(self.agent.cancel, job_id)
        bus.emit("hint", "\u25a0 Stopping all agent jobs" if job_id is None else f"\u25a0 Stopping job {job_id}")

    def push_to_talk(self) -> None:
        self.audio.speaker.stop()
        self.brain.interrupt()
        if settings.mic_enabled:
            bus.emit("wake", "ptt")
            self.audio.listener.arm(8.0, by="ptt")

    def shutdown(self) -> None:
        self.perception.stop()
        try:
            self.audio.listener._close_stream()
        except Exception:
            pass
