"""Full local PC, web, and MCP tools for Buddy agents.

Runs locally on the user's Windows PC: read, write, edit, move, delete files; run PowerShell; open apps/URLs;
search the web and read pages; plus any connected MCP servers from mcp_client.
"""
from __future__ import annotations

import asyncio
import fnmatch
import html
import inspect
import json
import os
import re
import shutil
import ssl
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import httpx

import howto
import mcp_client
import net_policy
from config import DATA_DIR, LLM

RESEARCH_FILE = DATA_DIR / "research.json"
DEFAULT_REASONING_MODEL = "qwen3:4b"
DEFAULT_CODING_MODEL = "qwen2.5-coder:3b"
DEFAULT_CTX = RESEARCH_CTX = LLM.num_ctx
DEFAULT_WORK_DIR = Path.home() / "Documents" / "BuddyAI Workspace"

VRAM_CAP_MIB = 13500  # upper fallback if GPU total VRAM cannot be queried


def effective_ctx() -> int:
    """VRAM-safe context window for the current PC (unless overridden by JARVIS_NUM_CTX)."""
    if os.environ.get("JARVIS_NUM_CTX"):
        return LLM.num_ctx
    try:
        import hw_setup

        return hw_setup.recommended_num_ctx(hw_setup.detect_specs())
    except Exception:
        return LLM.num_ctx

TOOLS_PROMPT = """You run locally on the user's own Windows PC with full access to this machine and the web.
You have tools to list folders, find, read, create, edit, move and delete files, search inside files, run PowerShell commands, open apps or URLs, search the web, read web pages, and use any connected MCP tools.
When the user asks you to inspect, build, fix, run, install, open, or research anything, use your tools directly instead of saying you can't or asking them to paste files. Paths like C:\\... are on this PC. The user's home folder is {home}. Unless the user specifies another location, create and edit work under {workspace}.
For a project folder: list it, read the README and main files, then act or answer from what you read.
When building a website, web app, or backend: design the palette/typography first (no purple-pink AI gradients, sparkle/emoji tiles, or dead '#' links), build a real working backend (FastAPI/Express + SQLite) wired to the frontend, and run audit_website (>= 18/24) and verify_backend before finishing."""

DEEP_RESEARCH_PROMPT = """Deep research is on. Take your time and be thorough:
1. Work out which questions need answering.
2. Investigate each with the tools: read every relevant file, search the web several times with different wordings, and open the most useful pages. Don't stop at the first result.
3. Only then write a complete answer: a short summary first, then sections with headings and specifics (names, numbers, dates), then what you'd recommend, and finally the sources you used (page links and file paths)."""

DEEP_RESEARCH_NUDGE = """Not enough research yet ({steps} tool calls, {searches} web searches, {pages} pages or files read). Keep investigating before you answer: search the web with new wordings that cover other angles, open the best results with read_webpage, and read any files you haven't. When you have at least 10 tool calls, 3 searches and 3 sources read, write the full answer."""

FORMAT_PROMPT = "Format with Markdown: short headings, bullet lists, **bold** key terms. No horizontal rules or block quotes."

LONG_TASK_ROUNDS = 80
_FILE_RE = re.compile(r"(?<![\w./\\:-])((?:[\w-]+[/\\])*[\w-]+\.(?:md|txt|csv|tsv|json|jsonl|ya?ml|toml|ini|py|js|ts|html|css|sql|ps1|sh|png|svg|xml|log))\b", re.I)


def is_long_task(text: str) -> bool:
    """A request with at least four numbered steps."""
    return len(re.findall(r"^\s*\d{1,2}[.)]\s+\S", text or "", re.M)) >= 4


def _job_folder(text: str) -> Path:
    return next((p for p in _existing_paths(text) if p.is_dir()), DEFAULT_WORK_DIR)


_LENGTH_RE = re.compile(r"(?:at least|minimum(?: of)?|min\.?|>=|\u2265|over|more than)\s*(\d{2,5})\s*words|(\d{2,5})\s*(?:\+|or more)\s*words|(\d{2,5})\s*words\s*(?:or more|minimum|min\b)|(\d{2,5})\s*(?:-|\u2013|to)\s*\d{2,5}\s*words", re.I)


def short_files(text: str) -> list[str]:
    """Files that are shorter than the length the request asks for, such as "report.md (400+ words)"."""
    folder, found = _job_folder(text), []
    for line in (text or "").splitlines():
        want, names = _LENGTH_RE.search(line), _FILE_RE.findall(line)
        if not want or not names:
            continue
        f, need = folder / names[0], int(next(g for g in want.groups() if g))
        if f.is_file():
            have = len(f.read_text(encoding="utf-8", errors="replace").split())
            if have < need:
                found.append(f"{names[0]} has {have} words but should have at least {need}")
    return found


def missing_files(text: str) -> list[str]:
    """Files the request names that do not exist, looked up in the folder it names or in the work folder."""
    folder = _job_folder(text)
    names = dict.fromkeys(m.replace("\\", "/") for m in _FILE_RE.findall(text or ""))
    return [n for n in names if not (folder / n).exists()]


def trim_old_results(msgs: list[dict], keep_last: int = 6) -> int:
    """Shorten long tool results and file contents from earlier rounds in place. The request and recent steps stay whole."""
    saved = 0
    for m in msgs[2:-keep_last]:
        if m.get("role") == "tool" and len(m.get("content") or "") > 500:
            saved += len(m["content"]) - 300
            m["content"] = m["content"][:300] + "\n[Shortened to save room. Run the tool again if you need the rest.]"
        for call in m.get("tool_calls") or []:
            args = (call.get("function") or {}).get("arguments")
            for k, v in (args.items() if isinstance(args, dict) else ()):
                if isinstance(v, str) and len(v) > 500:
                    saved += len(v) - 200
                    args[k] = v[:200] + " [shortened]"
        m.pop("thinking", None)
    return saved


def calls_in_text(text: str, allowed: set[str]) -> list[dict]:
    """Tool calls a model wrote as plain JSON instead of using the tool interface. Only whole-reply calls to known tools count."""
    body = re.sub(r"^```(?:json)?\s*|\s*```$|</?tool_call>", "", (text or "").strip()).strip()
    if not body.startswith("{") or '"arguments"' not in body and '"parameters"' not in body:
        return []
    try:
        data = json.loads(body)
    except ValueError:
        return []
    args = data.get("arguments", data.get("parameters"))
    return [{"function": {"name": data["name"], "arguments": args}}] if data.get("name") in allowed and isinstance(args, dict) else []


TOOL_NUDGE = ("You have not used a tool yet, and the path in my request exists on this PC. Use your tools now to do it or to look "
              "it up. Answer only from what the tools return.")

_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\n\"<>|*?]+")


def names_existing_path(text: str) -> bool:
    return bool(_existing_paths(text))


def _existing_paths(text: str) -> list[Path]:
    """Paths in the text that exist on this PC. Trailing words are dropped until one matches."""
    found = []
    for hit in _PATH_RE.findall(text or "")[:5]:
        words = hit.split(" ")
        for end in range(len(words), max(0, len(words) - 12), -1):
            candidate = " ".join(words[:end]).rstrip(" .,;:!?'\")")
            try:
                if len(candidate) > 3 and os.path.exists(candidate):
                    found.append(Path(candidate))
                    break
            except (OSError, ValueError):
                continue
    return found


WEAK_PC_CONTROL_PROMPT = """Weak-PC computer control mode (no usable GPU):
- Use shell commands and file APIs first, then Windows UI Automation. Screenshots are off by default and a last resort.
- Do one step at a time and verify the result before taking the next step.
- Always confirm before sending, buying, deleting, or changing settings.
- If a UI control cannot be identified reliably, stop and ask the user instead of guessing."""

SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "__pycache__", ".next", "dist", "build", ".cache", "AppData",
             "$Recycle.Bin", "Windows", ".idea", ".turbo", "target"}
TEXT_LIMIT = 14000


def _fn(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
TOOLS = [
    _fn("list_folder", "List the files and subfolders in a folder on this PC.", {"path": _S}, ["path"]),
    _fn("read_file", "Read a text, code, PDF or Word file on this PC. Long files come in parts; pass start_line to continue.",
        {"path": _S, "start_line": {"type": "integer"}}, ["path"]),
    _fn("write_file", "Create a file on this PC, or replace everything in an existing one, with the given text (creates parent folders "
        "automatically). To add to a file, use append_text.", {"path": _S, "content": _S}, ["path", "content"]),
    _fn("append_text", "Add new lines at the end of an existing text file and keep everything already in it. text holds only the new lines.",
        {"path": _S, "text": _S}, ["path", "text"]),
    _fn("set_value", "Change one setting in a .json, .ini, .cfg, .conf, .env, .toml or .yaml file and leave the rest as it is. For nested JSON use "
        "dots in the key, such as backup.keep.", {"path": _S, "key": _S, "value": _S}, ["path", "key", "value"]),
    _fn("edit_file", "Replace an exact piece of text in a file on this PC with new text. If path is a folder or a wildcard such as "
        "C:\\folder\\*.txt, it replaces the text everywhere in all matching files, including subfolders.",
        {"path": _S, "old_text": _S, "new_text": _S}, ["path", "old_text", "new_text"]),
    _fn("move_path", "Move or rename a file or folder on this PC. The source may use a wildcard such as C:\\folder\\*.log to move "
        "several files into a destination folder, which is created if needed.",
        {"source": _S, "destination": _S}, ["source", "destination"]),
    _fn("copy_path", "Copy a file on this PC and keep the original. The source may use a wildcard such as C:\\folder\\*.log to copy "
        "several files into a destination folder.", {"source": _S, "destination": _S}, ["source", "destination"]),
    _fn("delete_path", "Delete a file on this PC. The path may use a wildcard such as C:\\folder\\*.tmp to delete "
        "only the files that match.", {"path": _S}, ["path"]),
    _fn("find_files", "Find files or folders by name (wildcards allowed, e.g. *.py or *report*) under a folder, "
        "the user's home folder by default.", {"name": _S, "folder": _S}, ["name"]),
    _fn("search_text", "Search inside the text files under a folder for a word, phrase or regular expression.", {"query": _S, "folder": _S},
        ["query", "folder"]),
    _fn("run_powershell", "Run any PowerShell command on this PC and get its output (scripts, git, npm, python, system tasks, etc.).",
        {"command": _S, "cwd": _S}, ["command"]),
    _fn("open_app_or_url", "Open a file, folder, Windows app, or URL on this PC.", {"target": _S}, ["target"]),
    _fn("web_search", "Search the web. Returns result titles, links and snippets.", {"query": _S}, ["query"]),
    _fn("read_webpage", "Read the text of a web page.", {"url": _S}, ["url"]),
    _fn("audit_website", "Score a website folder out of 24 for AI-slop tells (gradients, emoji tiles, dead links, missing viewport) and return fixes.", {"path": _S}, ["path"]),
    _fn("verify_backend", "Verify a Python or Node backend compiles cleanly and exposes real API route handlers.", {"path": _S}, ["path"]),
    _fn("plan_fullstack_app", "Infer full-stack requirements (auth/accounts, DB, layered backend) and start an iterative build session.", {"goal": _S, "path": _S}, ["goal", "path"]),
    _fn("build_comment", "Add a mid-run user comment or new requirement to an active iterative build session.", {"session_id": _S, "comment": _S}, ["session_id", "comment"]),
    _fn("check_build_iteration", "Run frontend and static backend checks. Pass comment IDs only after implementing and checking those changes.", {"session_id": _S, "addressed_comment_ids": {"type": "array", "items": _S}}, ["session_id"]),
]


def _routing_cfg() -> dict:
    try:
        data = json.loads(RESEARCH_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_routing_cfg(updates: dict) -> None:
    cfg = _routing_cfg()
    cfg.update(updates)
    RESEARCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    RESEARCH_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def routing_settings() -> dict:
    cfg = _routing_cfg()
    return {
        "auto_route": bool(cfg.get("auto_route", True)),
        "chat_model": cfg.get("chat_model") or LLM.model,
        "reasoning_model": cfg.get("reasoning_model") or cfg.get("model") or DEFAULT_REASONING_MODEL,
        "coding_model": cfg.get("coding_model") or DEFAULT_CODING_MODEL,
        "setup_prompt_shown": bool(cfg.get("setup_prompt_shown", False)),
        "autopilot": bool(cfg.get("autopilot", False)),
    }


def set_routing_setting(key: str, value) -> None:
    _save_routing_cfg({key: value})


def model_that_can_see(model: str) -> str | None:
    """``model`` when it can look at images, otherwise the best installed one that can. None if there is none."""
    import asyncio

    from ollama_client import OllamaClient

    async def look() -> str | None:
        client = OllamaClient()
        caps = await client.model_capabilities(model)
        if caps is None or "vision" in caps:            # unknown on old Ollama versions: let the model try
            return model
        found = await client.find_model("vision")
        return found["name"] if found else None

    return asyncio.run(look())


def chat_model() -> str:
    return routing_settings()["chat_model"]


def choose_first_model() -> str:
    """Until the user picks a model, start with the recommended one if it is already installed. Returns it, or ""."""
    import os

    import hw_setup

    if _routing_cfg().get("chat_model") or os.environ.get("JARVIS_MODEL") or os.environ.get("BUDDY_MODEL"):
        return ""
    best = hw_setup.recommend_model(hw_setup.detect_specs()).chat_model
    if best == LLM.model or not {best, f"{best}:latest"} & installed_models():
        return ""
    set_chat_model(best)
    return best


def set_chat_model(name: str) -> None:
    set_routing_setting("chat_model", name)


def setup_prompt_shown() -> bool:
    return routing_settings()["setup_prompt_shown"]


def mark_setup_prompt_shown() -> None:
    set_routing_setting("setup_prompt_shown", True)


def research_model() -> str:
    return routing_settings()["reasoning_model"]


def set_research_model(name: str) -> None:
    set_routing_setting("reasoning_model", name)


def installed_models() -> set[str]:
    try:
        # Used to pick a model automatically, so leave out ones that would send the chat to ollama.com.
        return {m.get("name", "") for m in _ollama("/api/tags").get("models", [])
                if m.get("name") and not net_policy.is_remote_model(m)}
    except Exception:
        return set()


_CODING_RE = re.compile(
    r"\b(code|script|python|javascript|typescript|react|node\.?js|fastapi|django|flask|sql|regex|bug|debug|refactor|"
    r"compile|stack ?trace|traceback|exception|unit ?test|pytest|git|commit|pull ?request|dockerfile|api ?endpoint|"
    r"backend|frontend|html|css|c\+\+|rust|golang|java|powershell ?script|function|class|algorithm)\b",
    re.I,
)
_REASONING_RE = re.compile(
    r"\b(think (?:deeply|carefully|hard|through)|deep(?:ly)? analyze|reason(?:ing)?|compare|trade-?offs?|"
    r"pros and cons|architecture|system design|strategy|roadmap|prove|derive|math(?:ematical)?|equation|"
    r"multi-?step|evaluate|critique|research|in-?depth|comprehensive|detailed plan|why does)\b",
    re.I,
)


def classify_task(user_text: str) -> str:
    """Zero-latency heuristic router: keeps normal chat/PC commands on the fast model,
    escalating to specialist models only when real coding or deeper thinking is requested."""
    text = (user_text or "").strip()
    if not text:
        return "chat"
    if _CODING_RE.search(text):
        return "coding"
    if _REASONING_RE.search(text) or len(text) > 500:
        return "reasoning"
    return "chat"


def _match_installed(name: str, avail: set[str]) -> str | None:
    if not name:
        return None
    if name in avail:
        return name
    bare = name.removesuffix(":latest")
    if bare in avail:
        return bare
    if f"{bare}:latest" in avail:
        return f"{bare}:latest"
    return None


def pick_model(
    user_text: str,
    default_model: str,
    deep: bool = False,
    *,
    small_first: bool = True,
) -> tuple[str, str, bool]:
    """Return (model_name, task_label, should_offload) using adaptive hardware + learned usage."""
    cfg = routing_settings()
    if not cfg["auto_route"] and not deep:
        return default_model, "", False
    try:
        import auto_runtime

        avail = sorted(installed_models())
        chosen, label, is_power = auto_runtime.choose_auto_model(
            user_text,
            primary_model=default_model,
            reasoning_model=cfg["reasoning_model"],
            coding_model=cfg["coding_model"],
            installed=avail,
            deep=deep,
        )
        return chosen, label, is_power or (chosen != default_model)
    except Exception:
        pass
    avail = installed_models()
    if deep:
        target = _match_installed(cfg["reasoning_model"], avail)
        if target or not avail:
            chosen = target or cfg["reasoning_model"]
            return chosen, "deep research", chosen != default_model
        return default_model, "deep research", False
    task = classify_task(user_text)
    if task == "coding":
        target = _match_installed(cfg["coding_model"], avail)
        if target and target != default_model:
            return target, "coding", True
    elif task == "reasoning":
        target = _match_installed(cfg["reasoning_model"], avail)
        if target and target != default_model:
            return target, "thinking", True
    return default_model, "", False


def _ollama(path: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(f"{LLM.host.rstrip('/')}{path}", data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read() or b"{}")


def vram_used_mib() -> int:
    """Current GPU VRAM used in MiB via nvidia-smi, or 0 if unavailable."""
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        first = (r.stdout or "").strip().splitlines()[0].strip()
        return int(float(first))
    except Exception:
        return 0


def _vram_cap_mib() -> int:
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        total = int(float((r.stdout or "").strip().splitlines()[0].strip()))
        return max(1024, int(total * 0.82))
    except Exception:
        return VRAM_CAP_MIB


def enforce_vram_budget(keep_model: str = "") -> None:
    """Proactively offload competing Ollama models so ``keep_model`` fits inside VRAM."""
    if keep_model:
        try:
            import auto_runtime

            auto_runtime.prepare_for_model(keep_model, is_power_task=False, host=LLM.host)
            return
        except Exception:
            pass
    if vram_used_mib() < _vram_cap_mib():
        return
    try:
        loaded = [m.get("name", "") for m in _ollama("/api/ps").get("models", [])]
    except Exception:
        return
    for name in loaded:
        if name and name != keep_model and "embed" not in name:
            unload(name)


def make_room_for_research(model: str) -> None:
    """Unload the chat models so the specialist model has the GPU to itself. Embedding models stay loaded."""
    try:
        loaded = [m.get("name", "") for m in _ollama("/api/ps").get("models", [])]
    except Exception:
        return
    for name in loaded:
        if name and name != model and "embed" not in name:
            unload(name)


def unload(model: str) -> None:
    """Free a model's GPU memory now; Ollama reloads it on the next request that needs it."""
    try:
        _ollama("/api/generate", {"model": model, "keep_alive": 0})
    except Exception:
        pass


_BUILD_TOOLS = frozenset({"audit_website", "verify_backend", "plan_fullstack_app", "build_comment", "check_build_iteration"})
_BUILD_RE = re.compile(r"\b(web ?sites?|web ?apps?|web ?pages?|landing|frontend|front-end|backend|back-end|full-?stack|app|api|html|css|build session)\b", re.I)


def tools_for(user_text: str, tool_set: str = "full") -> list[dict]:
    """Tools to describe to the model. "lean" leaves out the site-building tools unless the request is about that."""
    if tool_set == "lean" and not _BUILD_RE.search(user_text or ""):
        return [t for t in all_tools() if t["function"]["name"] not in _BUILD_TOOLS]
    return all_tools()


def all_tools() -> list[dict]:
    """Built-in PC + web tools plus all tools from enabled MCP servers."""
    return TOOLS + mcp_client.manager.ollama_tools()


def describe(name: str, args: dict) -> str:
    """What the agent is doing, for the live status line."""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        return f"Using {parts[1]}: {parts[2]}" if len(parts) == 3 else name
    args = {k: v if isinstance(v, str) else str(v) for k, v in args.items()}    # models sometimes send lists or numbers
    a = args.get("path") or args.get("folder") or args.get("source") or args.get("target") or ""
    short = Path(a).name or a
    site = re.sub(r"^https?://(www\.)?", "", args.get("url", ""))[:60]
    return {
        "list_folder": f"Looking in {short}",
        "read_file": f"Reading {short}",
        "write_file": f"Writing {short}",
        "edit_file": f"Editing {short}",
        "set_value": f"Changing {args.get('key', 'a setting')} in {short}",
        "append_text": f"Adding to {short}",
        "move_path": f"Moving {short}",
        "copy_path": f"Copying {short}",
        "delete_path": f"Deleting {short}",
        "find_files": f"Finding {args.get('name', '')}",
        "search_text": f"Searching files for \u201c{args.get('query', '')}\u201d",
        "run_powershell": "Running PowerShell",
        "open_app_or_url": f"Opening {short[:50]}",
        "web_search": f"Searching the web for \u201c{args.get('query', '')}\u201d",
        "read_webpage": f"Reading {site}",
    }.get(name, name)


def _path(raw: str) -> Path:
    raw = (raw or "").strip().strip('"')
    # "In my workspace" makes models guess /workspace/x or ~/workspace/x. Neither exists; there is one workspace folder.
    guessed = re.match(r"(?:~|\.)?[/\\]*(?:my[ _-]?)?workspace(?:[/\\]+(.*))?$", raw, re.I)
    if guessed:
        raw = guessed.group(1) or "."
    p = Path(os.path.expandvars(os.path.expanduser(raw)))
    return p if p.is_absolute() else DEFAULT_WORK_DIR / p


def _walk(root: Path, deadline: float):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        yield Path(dirpath), dirnames, filenames
        if time.monotonic() > deadline:
            return


def _nearby(p: Path) -> str:
    """What the closest existing folder holds, so the model can correct a wrong name instead of guessing again."""
    folder = p.parent
    while not folder.is_dir() and folder != folder.parent:
        folder = folder.parent
    try:
        names = sorted(e.name + ("\\" if e.is_dir() else "") for e in folder.iterdir())
    except OSError:
        return "Use find_files to locate it."
    more = f" and {len(names) - 20} more" if len(names) > 20 else ""
    return f"{folder} contains: {', '.join(names[:20])}{more}." if names else f"{folder} is empty."


def _matches(p: Path) -> list[Path] | None:
    """Files a wildcard path stands for, or None when the path has no wildcard. Folders are never matched."""
    if not any(c in p.name for c in "*?") or p.exists():
        return None
    if not p.parent.is_dir():
        return []
    return sorted(e for e in p.parent.iterdir() if e.is_file() and fnmatch.fnmatch(e.name.lower(), p.name.lower()))


def deletes_folder(name: str, args: dict) -> bool:
    return name == "delete_path" and _path(str((args or {}).get("path") or ".")).is_dir()


def list_folder(path: str) -> str:
    p = _path(path)
    if not p.is_dir():
        return f"Not a folder: {p}"
    rows = []
    for e in sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))[:300]:
        try:
            rows.append(f"[folder] {e.name}" if e.is_dir() else f"{e.name}  ({e.stat().st_size:,} bytes)")
        except OSError:
            continue
    return f"{p}\n" + "\n".join(rows) if rows else f"{p} is empty"


def read_file(path: str, start_line: int = 1) -> str:
    p = _path(path)
    if p.is_dir():
        return list_folder(str(p))
    if not p.is_file():
        return f"File not found: {p}. {_nearby(p)}"
    suffix = p.suffix.lower()
    try:
        if suffix == ".pdf":
            from pypdf import PdfReader

            text = "\n".join(page.extract_text() or "" for page in PdfReader(str(p)).pages)
        elif suffix == ".docx":
            import docx

            text = "\n".join(par.text for par in docx.Document(str(p)).paragraphs)
        else:
            raw = p.read_bytes()[:5_000_000]
            if b"\x00" in raw[:4096]:
                return f"{p.name} is a binary file ({p.stat().st_size:,} bytes) and can't be read as text."
            text = raw.decode("utf-8", errors="replace")
    except ImportError as e:
        return f"Can't read {suffix} files yet ({e.name} isn't installed)."
    except OSError as e:
        return f"Can't read {p}: {e}"
    lines = text.splitlines()
    start = max(1, int(start_line or 1))
    out, size, end = [], 0, start - 1
    for i in range(start - 1, len(lines)):
        size += len(lines[i]) + 1
        if size > TEXT_LIMIT:
            break
        out.append(lines[i])
        end = i + 1
    more = f"\n[lines {start}-{end} of {len(lines)}; continue with start_line={end + 1}]" if end < len(lines) else ""
    return f"{p}\n" + "\n".join(out) + more


def _syntax_note(p: Path, text: str) -> str:
    """A warning when a file that was just written cannot be parsed, so the model can fix it straight away."""
    try:
        if p.suffix.lower() == ".py":
            compile(text, p.name, "exec", dont_inherit=True, flags=0x400)      # parse only, nothing runs
        elif p.suffix.lower() == ".json" and text.strip():
            json.loads(text)
    except SyntaxError as e:
        return f" Warning: it has a syntax error on line {e.lineno}: {e.msg}. Fix it."
    except ValueError as e:
        return f" Warning: it is not valid: {e}. Fix it."
    return ""


def _write_or_restore(p: Path, text: str) -> None:
    """Write a file, putting the old content back if the write fails part way, for example on a full disk."""
    before = p.read_bytes() if p.is_file() else None
    try:
        p.write_text(text, encoding="utf-8")
    except OSError:
        if before is not None:
            p.write_bytes(before)
        else:
            p.unlink(missing_ok=True)
        raise


def text_to_copy(args: dict, said: str) -> str:
    """What a file's new text may be copied from: the request, and the file as it is now."""
    try:
        p = _path(str(args.get("path") or ""))
        if args.get("path") and p.is_file() and p.stat().st_size < 200_000:
            return said + "\n" + p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return said


def fix_copied_words(content: str, said: str) -> str:
    """Repair a slip of qwen3-vl: after a line break it doubles the first letter of a word it was told to write, so "eggs"
    became "eegs" every time. Only touches a word the user never wrote, when they wrote the right one."""
    words = {w for w in re.findall(r"[A-Za-z]{3,}", said or "")}

    def repair(m: re.Match) -> str:
        w = m.group(1)
        if w in words or w[0] != w[1]:
            return w
        return next((u for u in (w[1:],) if u in words and not re.search(rf"\b{u}\b", content)),
                    next((u for u in sorted(words) if u[0] == w[0] and u[2:] == w[2:] and len(u) == len(w)
                          and not re.search(rf"\b{u}\b", content)), w))

    return re.sub(r"(?<=\n)([A-Za-z]{3,})\b", repair, content)


def write_file(path: str, content: str) -> str:
    from safety_gate import gate
    p = _path(path)
    op_id = gate.undo_mgr.snapshot("write_file", p)
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_or_restore(p, content)
    if p.read_text(encoding="utf-8") != content.replace("\r\n", "\n").replace("\r", "\n"):
        return f"Verification failed after writing {p}."
    gate.undo_mgr.record_post_state(op_id, p)
    return f"Verified {len(content):,} characters written to {p}.{_syntax_note(p, content)}"


_warned_overwrites: set[str] = set()


def _overwrite_refusal(name: str, args: dict) -> str:
    """Asked to add one line, small models often replace the whole file with it. The first such write is refused.

    Only a write that drops most of the existing lines counts. Asking again goes through, after the user's approval.
    """
    if name != "write_file":
        return ""
    p, new = _path(str(args.get("path") or ".")), str(args.get("content") or "")
    try:
        if not p.is_file() or p.stat().st_size > 2_000_000:
            return ""
        old = [x.strip() for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, UnicodeDecodeError):
        return ""
    kept = {x.strip() for x in new.splitlines()}
    lost = sum(x not in kept for x in old)
    key = str(p.resolve()).lower()
    if len(old) < 2 or lost * 2 <= len(old) or len(new) * 2 > sum(map(len, old)) or key in _warned_overwrites:
        _warned_overwrites.discard(key)
        return ""
    _warned_overwrites.add(key)
    return (f"Action withheld, and {p} is unchanged. This would remove {lost} of its {len(old)} lines. To add to the end of the file, use "
            "append_text. To change part of it, use edit_file. Call write_file again only if the user wants the old text gone.")


def append_text(path: str, text: str) -> str:
    from safety_gate import gate
    p = _path(path)
    if not p.is_file():
        return f"File not found: {p}. {_nearby(p)} Use write_file to create a new file."
    before = p.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in before else "\n"
    added = str(text).replace("\r\n", "\n").strip("\n")
    if not added.strip():
        return "Action withheld. There is no text to add."
    after = before + (nl if before and not before.endswith("\n") else "") + added.replace("\n", nl) + (nl if before.endswith("\n") or not before else "")
    problem = _broken_syntax(p, before, after)
    if problem:
        return f"Could not add to {p}. The result would not be valid JSON ({problem}), so nothing was changed. Use edit_file or set_value."
    op_id = gate.undo_mgr.snapshot("append_text", p)
    try:
        p.write_bytes(after.encode("utf-8"))
    except OSError:
        p.write_bytes(before.encode("utf-8"))
        raise
    if p.read_bytes().decode("utf-8") != after:
        return f"Verification failed after adding to {p}."
    gate.undo_mgr.record_post_state(op_id, p)
    return f"Verified. Added {len(added.splitlines())} line(s) to the end of {p}, and the rest is unchanged.{_syntax_note(p, after)}"


def _broken_syntax(p: Path, before: str, after: str) -> str:
    """Why an edit would leave a JSON file unreadable, or an empty string."""
    if p.suffix.lower() != ".json":
        return ""
    try:
        json.loads(before)
    except ValueError:
        return ""                                    # it was not plain JSON to begin with
    try:
        json.loads(after)
    except ValueError as e:
        return str(e)
    return ""


def _files_containing(p: Path, text: str) -> list[Path]:
    """Text files that an edit of a folder or wildcard path would change."""
    root, pattern = (p, "*") if p.is_dir() else (p.parent, p.name.lower())
    found = []
    if not text or not root.is_dir():
        return found
    for folder, _dirs, names in _walk(root, time.monotonic() + 15):
        for n in sorted(names):
            f = folder / n
            try:
                if fnmatch.fnmatch(n.lower(), pattern) and f.stat().st_size <= 2_000_000 and text in f.read_bytes().decode("utf-8"):
                    found.append(f)
            except (OSError, UnicodeDecodeError):
                continue
    return found


def _is_group(p: Path) -> bool:
    return p.is_dir() or (any(c in p.name for c in "*?") and not p.exists())


MAX_GROUP_EDIT = 200


def edit_file(path: str, old_text: str, new_text: str) -> str:
    from safety_gate import gate
    p = _path(path)
    if _is_group(p):
        files = _files_containing(p, old_text)
        if not files:
            return f"Could not find that exact text in any file under {p}. {_nearby(p / '_' if p.is_dir() else p)}"
        if len(files) > MAX_GROUP_EDIT:
            return f"Action withheld. {len(files)} files contain that text. Choose a smaller folder."
        done = []
        for f in files:
            before = f.read_bytes().decode("utf-8").replace("\r\n", "\n")
            after = before.replace(old_text, new_text)
            problem = _broken_syntax(f, before, after)
            if problem:
                done.append(f"Action withheld for {f}: the result would not be valid JSON ({problem}).")
                continue
            op_id = gate.undo_mgr.snapshot("edit_file", f)
            _write_or_restore(f, after)
            gate.undo_mgr.record_post_state(op_id, f)
            done.append(f"Verified update to {f}." if f.read_text(encoding="utf-8") == after else f"Verification failed after editing {f}.")
        return "\n".join(done)
    if not p.is_file():
        return f"File not found: {p}. {_nearby(p)}"
    text = p.read_text(encoding="utf-8", errors="replace")
    if not old_text or old_text not in text:
        why = "old_text was empty" if not old_text else "Could not find the exact old_text"
        shown = f"The file contains:\n{text[:1500]}" if len(text) <= 1500 else "Read the file first."
        return f"Could not edit {p}. {why}. Copy old_text exactly from the file. {shown}"
    updated = text.replace(old_text, new_text, 1)
    problem = _broken_syntax(p, text, updated)
    if problem:
        shown = f" The file still contains:\n{text[:1500]}" if len(text) <= 1500 else ""
        return f"Could not edit {p}. The result would not be valid JSON ({problem}), so nothing was changed. Use set_value for settings.{shown}"
    op_id = gate.undo_mgr.snapshot("edit_file", p)
    _write_or_restore(p, updated)
    if p.read_text(encoding="utf-8") != updated.replace("\r\n", "\n").replace("\r", "\n"):
        return f"Verification failed after editing {p}."
    gate.undo_mgr.record_post_state(op_id, p)
    return f"Verified update to {p}.{_syntax_note(p, updated)}"


def _like(old: str, new: str) -> str:
    """``new`` written in the quoting style of ``old``."""
    quote = old[:1] if old[:1] in "\"'" and old[-1:] == old[:1] and len(old) > 1 else ""
    return f"{quote}{new.strip(chr(34) + chr(39))}{quote}"


def set_value(path: str, key: str, value: str) -> str:
    p = _path(path)
    if not p.is_file():
        return f"File not found: {p}. {_nearby(p)}"
    text, key = p.read_text(encoding="utf-8"), str(key).strip()
    if p.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except ValueError as e:
            return f"Could not read {p} as JSON: {e}"
        spot, parts = data, [key] if isinstance(data, dict) and key in data else key.split(".")
        for part in parts[:-1]:
            spot = spot.get(part) if isinstance(spot, dict) else None
        if not isinstance(spot, dict) or parts[-1] not in spot:
            keys = ", ".join(map(str, data)) if isinstance(data, dict) else "a list"
            return f"Could not find the setting {key} in {p}. It has: {keys}."
        old = spot[parts[-1]]
        if isinstance(old, str):
            new = value if isinstance(value, str) else json.dumps(value)
        else:
            try:
                new = json.loads(value) if isinstance(value, str) else value
            except ValueError:
                new = value
        # Change only the value's own text when it is unambiguous, so the file keeps its formatting.
        pattern = re.compile(rf"({re.escape(json.dumps(parts[-1]))}\s*:\s*){re.escape(json.dumps(old, ensure_ascii=False))}(?=\s*[,}}\]\n])")
        spot[parts[-1]] = new
        if not isinstance(old, (dict, list)) and len(pattern.findall(text)) == 1:
            updated = pattern.sub(lambda m: m[1] + json.dumps(new, ensure_ascii=False), text)
        else:
            updated = json.dumps(data, indent=2, ensure_ascii=False) + ("\n" if text.endswith("\n") else "")
        if json.loads(updated) != data:
            return f"Could not change {key} in {p} safely, so nothing was changed."
    else:
        pattern = re.compile(rf"^(\s*(?:export\s+)?{re.escape(key)}\s*[=:]\s*)([^\r\n#;]*?)([ \t]*(?:[#;][^\r\n]*)?)$", re.M)
        hits = pattern.findall(text)
        if len(hits) != 1:
            why = "Could not find" if not hits else f"Found {len(hits)} settings named"
            return f"{why} {key} in {p}, so nothing was changed. The file contains:\n{text[:1500]}"
        updated = pattern.sub(lambda m: m[1] + _like(m[2], str(value)) + m[3], text)
    if updated == text:
        return f"{key} in {p} already has that value."
    return write_file(str(p), updated).replace(f"{len(updated):,} characters written to", f"{key} = {value} in")


def move_path(source: str, destination: str) -> str:
    from safety_gate import gate
    src, dst = _path(source), _path(destination)
    several = _matches(src)
    if several is not None:
        if not several:
            return f"Not found: {src}. {_nearby(src)}"
        if dst.is_file():
            return f"Action withheld. {dst} is a file, so it can't hold several files."
        return "\n".join(move_path(str(f), str(dst / f.name)) for f in several)
    if not src.exists():
        return f"Not found: {src}. {_nearby(src)}"
    # "Move a.log to archive" means into that folder. Without this it would become a file named archive.
    as_folder = destination.rstrip().endswith(("/", "\\")) or (src.suffix and not dst.suffix and dst.name != src.stem)
    if src.is_file() and (dst.is_dir() or (as_folder and not dst.exists())):
        dst = dst / src.name
    if dst.exists() or dst.is_symlink():
        return f"Action withheld. Destination already exists: {dst}."
    op_id = gate.undo_mgr.snapshot("move_path", src, dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    moved = Path(shutil.move(str(src), str(dst)))
    if src.exists() or not moved.exists():
        return f"Could not verify move from {src} to {moved}."
    gate.undo_mgr.record_post_state(op_id, src, dst)
    return f"Verified move from {src} to {moved}."


def copy_path(source: str, destination: str) -> str:
    from safety_gate import gate
    src, dst = _path(source), _path(destination)
    several = _matches(src)
    if several is not None:
        if not several:
            return f"Not found: {src}. {_nearby(src)}"
        if dst.is_file():
            return f"Action withheld. {dst} is a file, so it can't hold several files."
        return "\n".join(copy_path(str(f), str(dst / f.name)) for f in several)
    if src.is_dir():
        return f"Action withheld. {src} is a folder. Copy its files with a wildcard such as {src / '*'}."
    if not src.is_file():
        return f"Not found: {src}. {_nearby(src)}"
    as_folder = destination.rstrip().endswith(("/", "\\")) or (src.suffix and not dst.suffix and dst.name != src.stem)
    if dst.is_dir() or (as_folder and not dst.exists()):
        dst = dst / src.name
    if dst.exists() or dst.is_symlink():
        return f"Action withheld. Destination already exists: {dst}."
    op_id = gate.undo_mgr.snapshot("copy_path", dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if not src.is_file() or dst.stat().st_size != src.stat().st_size:
        return f"Could not verify the copy from {src} to {dst}."
    gate.undo_mgr.record_post_state(op_id, dst)
    return f"Verified copy of {src} at {dst}. The original is unchanged."


_warned_folders: set[str] = set()


def _delete_refusal(name: str, args: dict) -> str:
    """Small models asked to delete some files often delete the folder they are in, so the first try is always refused.

    whole_folder is left out of the tool description, and counts only after this refusal: when it was described, a 1.5B
    model set it straight away. The user still approves the deletion separately, with the number of files shown.
    """
    if not deletes_folder(name, args):
        return ""
    p = _path(str(args.get("path") or "."))
    key = str(p.resolve()).lower()
    if not any(p.iterdir()) or (key in _warned_folders and str(args.get("whole_folder")).lower() == "true"):
        return ""
    _warned_folders.add(key)
    return (f"Action withheld. {p} is a folder, and nothing was deleted. {_nearby(p / '_')} To delete some of its files, use their "
            "paths or a wildcard such as *.tmp. Set whole_folder to true only if the user asked to delete the folder itself.")


def delete_path(path: str, whole_folder: bool = False) -> str:
    from safety_gate import gate
    refusal = _delete_refusal("delete_path", {"path": path, "whole_folder": whole_folder})
    if refusal:
        return refusal
    p = _path(path)
    _warned_folders.discard(str(p.resolve()).lower())
    several = _matches(p)
    if several:
        return "\n".join(delete_path(str(f)) for f in several)
    if not p.exists():
        return f"Not found: {p}. {_nearby(p)}"
    op_id = gate.undo_mgr.snapshot("delete_path", p)
    if p.is_dir():
        shutil.rmtree(p)
    else:
        p.unlink()
    if p.exists() or p.is_symlink():
        return f"Could not verify deletion of {p}."
    gate.undo_mgr.record_post_state(op_id, p)
    return f"Verified deletion of {p}."


def find_files(name: str, folder: str = "") -> str:
    root = _path(folder) if folder else DEFAULT_WORK_DIR
    name = re.sub(r"^\^|\$$", "", name).replace("\\.", ".").replace(".*", "*") if re.search(r"\\\.|\.\*|\$$", name) else name
    if re.fullmatch(r"\.\w+", name):
        name = f"*{name}"
    pattern = name if any(c in name for c in "*?[") else f"*{name}*"
    hits, deadline = [], time.monotonic() + 12
    for dirpath, dirnames, filenames in _walk(root, deadline):
        for n in dirnames + filenames:
            if fnmatch.fnmatch(n.lower(), pattern.lower()):
                hits.append(str(dirpath / n) + ("\\" if n in dirnames else ""))
        if len(hits) >= 80:
            break
    if hits:
        return "\n".join(hits[:80])
    inside = "" if any(c in name for c in "*?[") or len(name) < 4 else search_text(name, str(root))
    if inside and not inside.startswith("No matches"):
        return f"No file is named {name}, but these files contain that text:\n{inside}"
    return f"No matches for {name} under {root}, in names or contents. {_nearby(root / '_')}"


def search_text(query: str, folder: str) -> str:
    root = _path(folder)
    if not root.exists():
        return f"Not found: {root}. {_nearby(root)}"
    lowered = query.lower()
    hits = _search(root, lambda line: lowered in line.lower())
    if hits:
        return "\n".join(hits)
    how = ""
    if re.search(r"[\\\[\](){}|^$*+?]", query) and not re.search(r"\([^()]*(?:[+*}|])[^()]*\)[+*{]", query):    # repeated groups can hang
        try:
            rx = re.compile(query, re.I)
            hits, how = _search(root, lambda line: rx.search(line[:500]) is not None), ""
        except re.error:
            pass
    else:
        words = {w for w in re.findall(r"\w{4,}", lowered)}
        if len(words) > 1:
            hits, how = _search(root, lambda line: all(w in line.lower() for w in words)), "No exact match, but these lines have all the words:\n"
    return how + "\n".join(hits) if hits else f"No matches for \u201c{query}\u201d under {root}. {_nearby(root / '_' if root.is_dir() else root)}"


def _search(root: Path, matches) -> list[str]:
    """Lines under a folder, or in one file, for which ``matches`` is true."""
    hits, deadline = [], time.monotonic() + 15
    for dirpath, _dirs, filenames in ([(root.parent, [], [root.name])] if root.is_file() else _walk(root, deadline)):
        for n in filenames:
            f = dirpath / n
            try:
                if f.stat().st_size > 2_000_000:
                    continue
                with f.open("r", encoding="utf-8", errors="ignore") as fh:
                    for i, line in enumerate(fh, 1):
                        if matches(line):
                            hits.append(f"{f}:{i}: {line.strip()[:200]}")
                            if len(hits) >= 60:
                                return hits
            except OSError:
                continue
    return hits


def run_powershell(command: str, cwd: str = "") -> str:
    blocked = net_policy.refuse_program("a PowerShell command")
    if blocked:
        return blocked
    work_dir = _path(cwd) if cwd else DEFAULT_WORK_DIR
    if not cwd:
        work_dir.mkdir(parents=True, exist_ok=True)
    if not work_dir.is_dir():
        return f"Working folder not found: {work_dir}"
    try:
        if os.name == "nt":
            cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            cmd = ["/bin/zsh", "-c", command]
            flags = 0
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=str(work_dir), creationflags=flags)
    except subprocess.TimeoutExpired:
        return "The command took longer than 120 seconds and was stopped."
    out = (r.stdout + ("\n" + r.stderr if r.stderr.strip() else "")).strip()
    outcome = "Command exited successfully" if r.returncode == 0 else "Command failed"
    return f"{outcome} (exit code {r.returncode}).\n{out[:TEXT_LIMIT]}".rstrip()


def open_app_or_url(target: str) -> str:
    t = (target or "").strip()
    if not t:
        return "Nothing to open."
    if net_policy.is_web_target(t) and not net_policy.url_allowed(t):
        return net_policy.refuse("opening a web page", t)
    if os.name == "nt":
        os.startfile(t)
    elif os.uname().sysname == "Darwin":
        subprocess.Popen(["open", t])
    else:
        subprocess.Popen(["xdg-open", t])
    return f"Opened {t}."


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(verify=ssl.create_default_context(),
                             headers={"User-Agent": howto.UA, "Accept-Language": "en-US,en;q=0.8"},
                             follow_redirects=True, timeout=httpx.Timeout(12.0, connect=6.0))


def _network_allowed() -> bool:
    from modes import mode_manager

    return not net_policy.offline() and bool(mode_manager.policy().network_cloud_allowed)


def web_search(query: str) -> str:
    if not _network_allowed():
        return net_policy.refuse("web search", always=True)
    async def go() -> str:
        async with _client() as c:
            urls, snippets = await howto._search(c, query)
        return (snippets + "\n\nLinks:\n" + "\n".join(urls[:8])) if urls else "No results."

    return asyncio.run(go())


def read_webpage(url: str) -> str:
    if not _network_allowed():
        return net_policy.refuse("reading a web page", url, always=True)
    async def go() -> str:
        async with _client() as c:
            r = await c.get(url)
        if r.status_code != 200:
            return f"The page answered with HTTP {r.status_code}."
        kind = r.headers.get("content-type", "").lower()
        if "pdf" in kind or url.lower().split("?")[0].endswith(".pdf"):
            import io

            from pypdf import PdfReader

            pdf = PdfReader(io.BytesIO(r.content))
            return "\n".join(page.extract_text() or "" for page in pdf.pages)[:TEXT_LIMIT] or "The PDF has no readable text."
        if "html" not in kind:
            if kind.startswith("text/") or "json" in kind or "xml" in kind:
                return r.text[:TEXT_LIMIT]
            return f"The page is a {kind or 'binary'} file, not readable text."
        title = re.search(r"(?is)<title[^>]*>(.*?)</title>", r.text)
        head = html.unescape(title.group(1)).strip() + "\n" if title else ""
        return (head + howto._text(r.text[:1_500_000]))[:TEXT_LIMIT] or "The page has no readable text."

    return asyncio.run(go())


def audit_website(path: str) -> str:
    from web_builder import audit_frontend_slop
    return json.dumps(audit_frontend_slop(_path(path)), indent=2)


def verify_backend(path: str) -> str:
    from web_builder import verify_backend as _vb
    return json.dumps(_vb(_path(path)), indent=2)


def plan_fullstack_app(goal: str, path: str) -> str:
    from web_builder import start_build_session
    return json.dumps(start_build_session(goal, _path(path)), indent=2)


def build_comment(session_id: str, comment: str) -> str:
    from web_builder import add_build_comment
    return json.dumps(add_build_comment(session_id, comment), indent=2)


def check_build_iteration(session_id: str, addressed_comment_ids: list[str] | None = None) -> str:
    from web_builder import evaluate_build_iteration
    return json.dumps(evaluate_build_iteration(session_id, addressed_comment_ids), indent=2)


_RUN = {
    "list_folder": list_folder, "read_file": read_file, "write_file": write_file, "edit_file": edit_file, "set_value": set_value,
    "append_text": append_text, "move_path": move_path, "copy_path": copy_path, "delete_path": delete_path, "find_files": find_files, "search_text": search_text,
    "run_powershell": run_powershell, "open_app_or_url": open_app_or_url,
    "web_search": web_search, "read_webpage": read_webpage,
    "audit_website": audit_website, "verify_backend": verify_backend,
    "plan_fullstack_app": plan_fullstack_app, "build_comment": build_comment,
    "check_build_iteration": check_build_iteration,
}


_READ_ONLY = frozenset({
    "list_folder", "read_file", "find_files", "search_text", "web_search", "read_webpage",
    "audit_website", "verify_backend", "plan_fullstack_app", "check_build_iteration",
})
def _user_named(target: str, user_text: str) -> bool:
    """True when the user's own words name what is about to be opened."""
    said = (user_text or "").lower()
    t = (target or "").strip().lower()
    if not t or not said:
        return False
    if t in said:
        return True
    if net_policy.is_web_target(t):
        # The address must not carry anything extra, or a page could smuggle data out in a link the user half asked for.
        parts = urlsplit(t if "://" in t else f"//{t}")
        if parts.path.strip("/") or parts.query or parts.fragment or parts.username:
            return False
        labels = (parts.hostname or "").removeprefix("www.").split(".")
        return len(labels) == 2 and re.search(rf"\b{re.escape(labels[0])}\b", said) is not None
    return re.search(rf"\b{re.escape(Path(t).name.removesuffix('.exe'))}\b", said) is not None


def needs_approval(name: str, args: dict, user_text: str = "") -> str:
    """Only explicitly registered read-only tools may run unattended."""
    if name == "open_app_or_url":
        # Opening runs a program or sends a request, so a web page or file must not be able to trigger it.
        target = str((args or {}).get("target") or "")
        return "" if _user_named(target, user_text) else f"Open this on your PC:\n{target}"
    if name in _READ_ONLY:
        return ""
    if name == "delete_path":
        p = _path(str((args or {}).get("path") or "."))
        if p.is_dir():
            count = sum(len(files) for _d, _n, files in os.walk(p))
            return f"Delete this whole folder and the {count} files in it:\n{p}"
        files = _matches(p)
        return "Delete:\n" + "\n".join(str(f) for f in (files or [p]))
    if name == "edit_file" and _is_group(_path(str((args or {}).get("path") or "."))):
        files = _files_containing(_path(str(args.get("path") or ".")), str(args.get("old_text") or ""))
        return (f"Replace \u201c{args.get('old_text', '')}\u201d with \u201c{args.get('new_text', '')}\u201d in {len(files)} files:\n"
                + "\n".join(str(f) for f in files[:MAX_GROUP_EDIT]))
    if name == "write_file":
        p = _path(str((args or {}).get("path") or "."))
        if p.is_file():
            return (f"Replace everything in {p} ({p.stat().st_size:,} bytes now) with this text "
                    f"({len(str(args.get('content') or '').encode('utf-8')):,} bytes):\n{args.get('content') or ''}")
    return f"Confirm {name}:\n{json.dumps(args or {}, ensure_ascii=False, indent=2)}"


def run(
    name: str,
    args: dict,
    *,
    approve=None,
    user_text: str = "",
    provenance=None,
    idempotency_key: str | None = None,
    turn_id: str = "",
) -> str:
    from safety_gate import Provenance, classify_risk, gate, verify_tool_result

    if not isinstance(args, dict):
        return f"Bad arguments for {name}: expected an object."

    if isinstance(args.get("content"), str):
        args = {**args, "content": fix_copied_words(args["content"], text_to_copy(args, user_text))}
    prov = provenance if provenance is not None else Provenance.TRUSTED_USER
    tier = classify_risk(name, args)
    t0 = time.perf_counter()
    refusal = _delete_refusal(name, args) or _overwrite_refusal(name, args)
    if refusal:
        return refusal                                      # before asking the user to approve it
    action = needs_approval(name, args, user_text)
    if action and approve is None:
        return "Action withheld. User approval is required."

    cached = gate.check_duplicate(name, args, idempotency_key=idempotency_key)
    if cached is not None:
        gate.store.log_run(
            turn_id=turn_id, tool=name, args=args, risk_tier=tier,
            decision="cached_receipt", approved_by="receipt_store",
            status="cached", verified=True, duration_ms=0.0, result_preview=cached,
        )
        return cached

    # Use unified SafetyGate for every tool call (including MCP and file mutations)
    allowed, reason, approved_by = gate.authorize_sync(
        name,
        args,
        user_text=user_text or ("approved" if approve is not None else ""),
        provenance=prov,
        # Show the files a deletion or a wide edit will touch rather than the raw arguments.
        approve_cb=((lambda _summary: approve(action)) if name in ("delete_path", "edit_file", "write_file") else approve) if action else None,
        source="workspace",
    )
    if not allowed:
        gate.store.log_run(
            turn_id=turn_id, tool=name, args=args, risk_tier=tier,
            decision="blocked", approved_by=approved_by,
            status="blocked", verified=False, duration_ms=(time.perf_counter() - t0) * 1000,
            result_preview=reason,
        )
        return reason

    if name.startswith("mcp__"):
        out = mcp_client.manager.call_tool(name, args or {}, user_text=user_text, _via_gate=True)
    else:
        fn = _RUN.get(name)
        if fn is None:
            return f"Unknown tool {name}."
        try:
            # Models send "" for options they don't use, but an empty value for a required one is meant.
            optional = {k for k, v in inspect.signature(fn).parameters.items() if v.default is not inspect.Parameter.empty}
            out = fn(**{k: v for k, v in (args or {}).items() if v is not None and not (v == "" and k in optional)})
        except TypeError as e:
            out = f"Bad arguments for {name}: {e}"
        except Exception as e:
            out = f"{name} failed: {e}"

    # CaMeL taint tagging for untrusted file/web outputs
    if name == "read_file":
        gate.camel.scan_untrusted(out, Provenance.UNTRUSTED_FILE, str(args.get("path", "")))
    elif name in ("web_search", "read_webpage"):
        gate.camel.scan_untrusted(out, Provenance.UNTRUSTED_WEB, str(args.get("url") or args.get("query") or ""))

    verified, _vmsg = verify_tool_result(name, args, out)
    if verified:
        gate.record_receipt(name, args, out, idempotency_key=idempotency_key)
    gate.store.log_run(
        turn_id=turn_id, tool=name, args=args, risk_tier=tier,
        decision="allowed", approved_by=approved_by,
        status="ok" if verified else "unverified", verified=verified,
        duration_ms=(time.perf_counter() - t0) * 1000, result_preview=out,
    )
    return out
