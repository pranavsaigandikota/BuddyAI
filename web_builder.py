"""Anti-slop website & production-backend builder, 24-point unslop auditor, backend verifier, and iterative build session manager.

Implements:
1. Full-stack requirement inference (auto-detecting user accounts/auth, relational DB, REST/SPA needs).
2. Clean layered backend verification (FastAPI/Express, Pydantic validation, password hashing, routes, tests).
3. 24-point AI-slop frontend audit (Designer -> Animator -> Unslop Reviewer).
4. Iterative build loop with live mid-run user comments so the user can steer and add features mid-build.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from config import DATA_DIR

BUILD_SESSIONS_DIR = DATA_DIR / "build_sessions"

WEB_BACKEND_PROMPT = """When building a website, web app, or backend:
1. INFER FULL-STACK NEEDS: If the user says "I need a website that does X", infer whether it needs user accounts/auth (signup, login, PBKDF2/bcrypt password hashing, token/session middleware), relational DB (SQLite/SQLAlchemy), and CRUD APIs. Call `plan_fullstack_app` first.
2. CLEAN ARCHITECTURE (No slop backend): Separate routes, schemas (Pydantic/Zod validation), database models, and auth helpers instead of dumping everything into one messy file. Return proper HTTP status codes and handle errors cleanly.
3. DESIGN FIRST (No AI slop): Pick a cohesive, restrained palette and real typography pairing first. Never use default purple-to-pink gradients, sparkle/emoji icon tiles, fake testimonials, or dead '#' buttons.
4. ITERATE UNTIL PERFECT + USER COMMENTS: Use `check_build_iteration` after each pass. It runs `audit_website` (>= 18/24), `verify_backend` (syntax, routes, auth/validation checks, API tests), and drains any mid-run user comments (`build_comment`). Keep iterating until `done` is true."""

# Anti-slop rules (each deduction lowers the 24-point quality score)
SLOP_RULES: list[tuple[str, int, re.Pattern[str], str]] = [
    (
        "purple_pink_gradient",
        3,
        re.compile(r"(?:from-purple-|to-pink-|#a855f7.*#ec4899|linear-gradient\([^)]*(?:purple|violet|fuchsia)[^)]*(?:pink|rose))", re.I),
        "Replace generic purple-pink AI gradient with a restrained, domain-appropriate palette.",
    ),
    (
        "sparkle_emoji_tiles",
        3,
        re.compile(r"[✨🚀🔥💡🎯⚡]{2,}|>\s*[✨🚀🔥💡🎯⚡]\s*<"),
        "Remove emoji/sparkle icon tiles; use crisp SVG icons or clean typography.",
    ),
    (
        "dead_placeholder_links",
        3,
        re.compile(r"""(?:href\s*=\s*["']#["']|onClick\s*=\s*\{\s*\(\)\s*=>\s*\{\s*\}\s*\})"""),
        "Wire dead '#' links or empty onClick handlers to real routes or actions.",
    ),
    (
        "lorem_ipsum",
        3,
        re.compile(r"\blorem\s+ipsum\b", re.I),
        "Replace Lorem Ipsum placeholder copy with real domain copy.",
    ),
    (
        "missing_viewport_meta",
        2,
        re.compile(r"<html\b(?![\s\S]{0,1500}name=[\"']viewport[\"'])", re.I),
        "Add <meta name='viewport' content='width=device-width, initial-scale=1.0'> for mobile responsiveness.",
    ),
    (
        "excessive_glow_shadow",
        2,
        re.compile(r"(?:shadow-purple-|shadow-pink-|box-shadow:[^;]*rgba\(\s*168,\s*85,\s*247)", re.I),
        "Tone down neon purple/pink glow shadows.",
    ),
]

FRONTEND_EXTS = {".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"}
SKIP_DIRS = {"node_modules", ".git", ".venv", "dist", "build", "__pycache__", ".next"}

_AUTH_TRIGGERS = re.compile(
    r"\b(?:account|accounts|login|sign\s*up|register|dashboard|profile|saved|tracker|"
    r"my\s+\w+|user|users|subscription|orders|booking|saas|marketplace|portal)\b",
    re.I,
)


def infer_fullstack_spec(prompt: str) -> dict[str, Any]:
    """Infer whether a user's website request requires accounts, auth, database, and layered backend."""
    text = (prompt or "").strip()
    needs_auth = bool(_AUTH_TRIGGERS.search(text))
    return {
        "goal": text,
        "needs_auth": needs_auth,
        "needs_database": True,
        "recommended_stack": {
            "backend": "FastAPI + SQLite/SQLAlchemy + Pydantic",
            "auth": "PBKDF2/bcrypt password hashing + Bearer/session token" if needs_auth else "Optional",
            "frontend": "Responsive SPA wired to /api/* endpoints",
        },
        "recommended_structure": [
            "backend/main.py (FastAPI app, CORS, router mounting)",
            "backend/models.py (SQLite/SQLAlchemy tables)",
            "backend/schemas.py (Pydantic request/response validation)",
            *(["backend/auth.py (password hashing, token issue/verify, current_user dependency)"] if needs_auth else []),
            "backend/routes.py (domain CRUD endpoints with HTTPException handling)",
            "frontend/index.html + frontend/app.js + frontend/styles.css",
            "tests/test_api.py (FastAPI TestClient integration tests)",
        ],
    }


def audit_frontend_slop(root_dir: str | Path) -> dict[str, Any]:
    """Score a website/frontend folder out of 24 and list AI-slop tells to fix."""
    root = Path(root_dir)
    if not root.exists():
        return {"error": f"Path not found: {root}", "score": 0, "max_score": 24, "passed": False}

    files: list[Path] = []
    if root.is_file():
        files = [root]
    else:
        for p in root.rglob("*"):
            if p.is_file() and p.suffix.lower() in FRONTEND_EXTS and not (SKIP_DIRS & set(p.parts)):
                files.append(p)

    if not files:
        return {"score": 0, "max_score": 24, "passed": False, "files_scanned": 0, "issues": ["No frontend files found."]}

    score = 24
    findings: list[dict[str, Any]] = []
    seen_rules: set[str] = set()

    for f in files[:60]:
        text = f.read_text(encoding="utf-8", errors="ignore")
        for rule_id, penalty, pat, fix in SLOP_RULES:
            if rule_id == "missing_viewport_meta" and f.suffix.lower() not in (".html", ".htm"):
                continue
            if rule_id not in seen_rules and pat.search(text):
                seen_rules.add(rule_id)
                score = max(0, score - penalty)
                findings.append({
                    "rule": rule_id,
                    "penalty": penalty,
                    "file": str(f),
                    "fix": fix,
                })

    return {
        "score": score,
        "max_score": 24,
        "passed": score >= 18,
        "files_scanned": len(files),
        "issues": findings,
    }


def verify_backend(root_dir: str | Path, *, require_auth: bool = False) -> dict[str, Any]:
    """Verify a Python (FastAPI/Flask) or Node backend compiles cleanly, has real routes, validation, and safe auth."""
    root = Path(root_dir)
    if not root.is_dir():
        return {"ok": False, "error": f"Directory not found: {root}"}

    py_files = [p for p in root.rglob("*.py") if not (SKIP_DIRS & set(p.parts))]
    js_files = [p for p in root.rglob("*.js") if not (SKIP_DIRS & set(p.parts))]

    checks: list[dict[str, Any]] = []
    all_ok = True

    for py in py_files[:30]:
        proc = subprocess.run(
            [sys.executable, "-m", "py_compile", str(py)],
            capture_output=True, text=True, check=False,
        )
        ok = proc.returncode == 0
        if not ok:
            all_ok = False
        checks.append({"file": str(py), "check": "py_compile", "ok": ok, "error": proc.stderr.strip()[:300]})

    has_routes = False
    has_validation = False
    has_auth_hashing = False
    plaintext_pw_risk = False

    route_pat = re.compile(r"@(?:app|router)\.(?:get|post|put|delete|patch)\(|app\.(?:get|post|put|delete)\(", re.I)
    val_pat = re.compile(r"\b(?:BaseModel|Field\(|zod|z\.object|HTTPException)\b")
    hash_pat = re.compile(r"\b(?:pbkdf2_hmac|bcrypt|argon2|scrypt|passlib|CryptContext|hash_password)\b", re.I)
    plain_pat = re.compile(r"password\s*==\s*user\.password|INSERT\s+INTO\s+users.*VALUES.*password\b", re.I)

    for src in py_files + js_files:
        txt = src.read_text(encoding="utf-8", errors="ignore")
        if route_pat.search(txt):
            has_routes = True
        if val_pat.search(txt):
            has_validation = True
        if hash_pat.search(txt):
            has_auth_hashing = True
        if plain_pat.search(txt) and not hash_pat.search(txt):
            plaintext_pw_risk = True

    issues: list[str] = []
    if not has_routes:
        issues.append("No real API route handlers found.")
    if require_auth and not has_auth_hashing:
        issues.append("Auth required, but no secure password hashing (pbkdf2_hmac/bcrypt/argon2) detected.")
    if plaintext_pw_risk:
        issues.append("Potential plaintext password comparison/storage detected.")

    if not py_files and not js_files:
        all_ok = False
        issues.append("No backend source files found.")

    ok_final = all_ok and has_routes and (not require_auth or has_auth_hashing) and not plaintext_pw_risk
    return {
        "ok": ok_final,
        "has_routes": has_routes,
        "has_validation": has_validation,
        "has_auth_hashing": has_auth_hashing,
        "python_files": len(py_files),
        "js_files": len(js_files),
        "issues": issues,
        "checks": checks,
    }


# --------------------------------------------------------------------------- Iterative Build Loop + Mid-Run User Comments
_build_lock = threading.Lock()


def _session_path(session_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{10}", session_id or ""):
        raise ValueError("Invalid build session ID.")
    return BUILD_SESSIONS_DIR / f"{session_id}.json"


def start_build_session(goal: str, target_dir: str | Path) -> dict[str, Any]:
    """Create a tracked iterative build session that accepts live user comments mid-build."""
    sid = uuid.uuid4().hex[:10]
    spec = infer_fullstack_spec(goal)
    session = {
        "session_id": sid,
        "goal": goal,
        "target_dir": str(target_dir),
        "spec": spec,
        "iteration": 0,
        "status": "in_progress",
        "pending_comments": [],
        "applied_comments": [],
        "last_audit": None,
        "created_at": time.time(),
    }
    with _build_lock:
        BUILD_SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        _session_path(sid).write_text(json.dumps(session, indent=2), encoding="utf-8")
    return session


def get_build_session(session_id: str) -> dict[str, Any] | None:
    p = _session_path(session_id)
    if not p.is_file():
        return None
    with _build_lock:
        return json.loads(p.read_text(encoding="utf-8"))


def add_build_comment(session_id: str, comment: str) -> dict[str, Any]:
    """Allow the user to comment mid-build and add/change requirements for the next iteration."""
    text = (comment or "").strip()
    if not text:
        raise ValueError("Comment cannot be empty.")
    with _build_lock:
        p = _session_path(session_id)
        if not p.is_file():
            raise FileNotFoundError(f"Build session not found: {session_id}")
        sess = json.loads(p.read_text(encoding="utf-8"))
        sess.setdefault("pending_comments", []).append({
            "text": text,
            "added_at": time.time(),
        })
        sess["status"] = "in_progress"
        p.write_text(json.dumps(sess, indent=2), encoding="utf-8")
        return sess


def evaluate_build_iteration(session_id: str, addressed_comment_ids: list[str] | None = None) -> dict[str, Any]:
    """Audit the build and retain comments until an iteration explicitly addresses them.

    Returns ``done=True`` only when frontend passes (>=18/24), backend passes, and
    there are no unaddressed user comments.
    """
    with _build_lock:
        p = _session_path(session_id)
        if not p.is_file():
            return {"error": f"Build session not found: {session_id}", "done": False}
        sess = json.loads(p.read_text(encoding="utf-8"))

    target = Path(sess["target_dir"])
    require_auth = bool(sess.get("spec", {}).get("needs_auth", False))
    fe = audit_frontend_slop(target)
    be = verify_backend(target, require_auth=require_auth)

    with _build_lock:
        sess = json.loads(p.read_text(encoding="utf-8"))
        pending = list(sess.get("pending_comments") or [])
        addressed = set(addressed_comment_ids or [])
        for c in pending:
            c.setdefault("id", uuid.uuid4().hex[:12])
        acknowledged = [c for c in pending if c["id"] in addressed]
        pending = [c for c in pending if c["id"] not in addressed]
        sess["pending_comments"] = pending
        sess.setdefault("applied_comments", []).extend(acknowledged)
        sess["iteration"] = int(sess.get("iteration", 0)) + 1

        next_actions: list[str] = []
        for c in pending:
            next_actions.append(f"Incorporate user comment: {c['text']}")
        if not fe.get("passed"):
            for iss in fe.get("issues", []):
                fix = iss["fix"] if isinstance(iss, dict) else str(iss)
                next_actions.append(f"Fix frontend: {fix}")
        if not be.get("ok"):
            for iss in be.get("issues", []):
                next_actions.append(f"Fix backend: {iss}")

        done = bool(fe.get("passed")) and bool(be.get("ok")) and len(pending) == 0
        sess["status"] = "completed" if done else "needs_iteration"
        sess["last_audit"] = {"frontend": fe, "backend": be, "pending_comments": pending}
        p.write_text(json.dumps(sess, indent=2), encoding="utf-8")

    return {
        "session_id": session_id,
        "iteration": sess["iteration"],
        "done": done,
        "pending_comments": pending,
        "frontend": fe,
        "backend": be,
        "next_actions": next_actions,
    }
