"""Regulated document pipeline, evidence-linked output, and hash-chained audit trail.

Implements:
  1. Immutable original hashing (SHA-256) + copy-only processing.
  2. Text-layer extraction + optional OCR/vision comparison with conflict detection.
  3. Evidence-linked fields: {value, document_hash, page, bbox, quoted_text, status}.
     Code (not a model) verifies the quote exists at (document_hash, page).
  4. Append-only SHA-256 hash-chained audit log (data/audit_chain.jsonl) with
     optional HMAC/keyed signature for write-once export & offline verification.
  5. Zero-trust dual-LLM boundary: untrusted document text is stripped of tool
     capabilities and scanned for prompt-injection patterns before extraction.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from config import DATA_DIR
from safety_gate import INJECTION_PATTERNS

VALID_EVIDENCE_STATUSES = frozenset({"found", "not_found", "conflicting", "needs_review"})
CRITICAL_CONFLICT_RE = re.compile(
    r"\b(?:mg|ml|mcg|mm|cm|in|kg|lb|dose|dosage|tolerance|part|cpt|icd|npi|\d+(?:\.\d+)?)\b",
    re.I,
)


@dataclass
class PageSpan:
    page: int
    bbox: tuple[float, float, float, float]
    text: str
    ocr_text: str = ""
    readable: bool = True


@dataclass
class EvidenceField:
    name: str
    value: str
    document_hash: str
    page: int
    bbox: tuple[float, float, float, float]
    quoted_text: str
    status: str = "found"               # found | not_found | conflicting | needs_review
    checked_pages: list[int] = field(default_factory=list)
    checked_rules: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def verify_evidence_field(
    fld: EvidenceField,
    pages_by_doc: dict[str, dict[int, str]],
) -> EvidenceField:
    """Deterministic code check: confirm quoted_text actually exists at (document_hash, page).

    No valid quote -> value is cleared and status becomes 'not_found' (or kept 'needs_review').
    """
    if fld.status not in VALID_EVIDENCE_STATUSES:
        fld.status = "needs_review"
    doc_pages = pages_by_doc.get(fld.document_hash) or {}
    page_text = doc_pages.get(fld.page, "")
    quote = (fld.quoted_text or "").strip()

    if not quote or not page_text:
        return EvidenceField(
            name=fld.name,
            value="",
            document_hash=fld.document_hash,
            page=fld.page,
            bbox=fld.bbox,
            quoted_text="",
            status="not_found" if fld.status != "conflicting" else "conflicting",
            checked_pages=fld.checked_pages or sorted(doc_pages.keys()),
            checked_rules=fld.checked_rules or ["quote_presence_check"],
        )

    norm_page = re.sub(r"\s+", " ", page_text).lower()
    norm_quote = re.sub(r"\s+", " ", quote).lower()
    if norm_quote not in norm_page:
        return EvidenceField(
            name=fld.name,
            value="",
            document_hash=fld.document_hash,
            page=fld.page,
            bbox=fld.bbox,
            quoted_text="",
            status="needs_review",
            checked_pages=fld.checked_pages or sorted(doc_pages.keys()),
            checked_rules=(fld.checked_rules or []) + ["quote_mismatch"],
        )
    if fld.value and norm_quote and str(fld.value).strip().lower() not in norm_quote:
        fld.status = "needs_review"
    return fld


def compare_text_and_ocr(text_layer: str, ocr_text: str) -> tuple[bool, str]:
    """Compare extracted text layer against OCR/vision reading for critical disagreements."""
    t = re.sub(r"\s+", " ", (text_layer or "").strip())
    o = re.sub(r"\s+", " ", (ocr_text or "").strip())
    if not t or not o or t.lower() == o.lower():
        return False, ""
    t_tokens = set(CRITICAL_CONFLICT_RE.findall(t.lower()))
    o_tokens = set(CRITICAL_CONFLICT_RE.findall(o.lower()))
    if t_tokens != o_tokens:
        diff = sorted(t_tokens ^ o_tokens)[:6]
        return True, f"Text/OCR disagreement on critical tokens: {', '.join(diff)}"
    return False, ""


def scan_document_injections(text: str) -> list[str]:
    """Detect prompt-injection payloads inside untrusted PDFs/documents."""
    hits: list[str] = []
    for pat in INJECTION_PATTERNS:
        m = pat.search(text or "")
        if m:
            hits.append(m.group(0))
    return hits


def ingest_document(
    src_path: Path,
    work_dir: Path,
    *,
    ocr_pages: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Hash original file, copy into ``work_dir``, extract text layer, and flag unread/conflicting pages."""
    src_path = Path(src_path)
    doc_hash = sha256_file(src_path)
    copies_dir = work_dir / "copies"
    copies_dir.mkdir(parents=True, exist_ok=True)
    copy_path = copies_dir / f"{doc_hash[:16]}_{src_path.name}"
    shutil.copy2(src_path, copy_path)

    pages: dict[int, str] = {}
    unread_pages: list[int] = []
    conflicts: list[dict[str, Any]] = []
    injections: list[dict[str, Any]] = []

    ext = src_path.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(copy_path))
            for idx, page in enumerate(reader.pages, 1):
                txt = (page.extract_text() or "").strip()
                ocr = (ocr_pages or {}).get(idx, "").strip()
                if not txt and not ocr:
                    unread_pages.append(idx)
                pages[idx] = txt or ocr
                has_conflict, reason = compare_text_and_ocr(txt, ocr)
                if has_conflict:
                    conflicts.append({"page": idx, "reason": reason})
                inj = scan_document_injections(pages[idx])
                if inj:
                    injections.append({"page": idx, "patterns": inj})
        except Exception as exc:
            unread_pages.append(1)
            pages[1] = ""
            conflicts.append({"page": 1, "reason": f"PDF parse error: {exc}"})
    else:
        txt = copy_path.read_text(encoding="utf-8", errors="replace").strip()
        ocr = (ocr_pages or {}).get(1, "").strip()
        if not txt and not ocr:
            unread_pages.append(1)
        pages[1] = txt or ocr
        has_conflict, reason = compare_text_and_ocr(txt, ocr)
        if has_conflict:
            conflicts.append({"page": 1, "reason": reason})
        inj = scan_document_injections(pages[1])
        if inj:
            injections.append({"page": 1, "patterns": inj})

    return {
        "source_name": src_path.name,
        "document_hash": doc_hash,
        "copy_path": str(copy_path),
        "pages": pages,
        "unread_pages": unread_pages,
        "conflicts": conflicts,
        "injection_alerts": injections,
        "complete": len(unread_pages) == 0,
    }


class HashChainedAuditLog:
    """Append-only SHA-256 hash-chained audit trail with optional HMAC signature."""

    def __init__(self, log_path: Path | None = None, *, hmac_key: bytes | None = None) -> None:
        self.log_path = log_path or (DATA_DIR / "workspaces" / "regulated" / "audit_chain.jsonl")
        self._hmac_key = hmac_key
        self._lock = threading.Lock()

    def _last_hash_locked(self) -> str:
        if not self.log_path.is_file():
            return "GENESIS"
        last_line = ""
        with open(self.log_path, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    last_line = line.strip()
        if not last_line:
            return "GENESIS"
        try:
            return str(json.loads(last_line).get("record_hash") or "GENESIS")
        except Exception:
            return "GENESIS"

    def append(
        self,
        *,
        event_type: str,
        user: str,
        details: dict[str, Any],
        input_hashes: list[str] | None = None,
        model_hash: str = "",
        prompt_hash: str = "",
        rule_version: str = "1.0",
    ) -> dict[str, Any]:
        with self._lock:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            prev_hash = self._last_hash_locked()
            payload = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "event_type": event_type,
                "user": user,
                "input_hashes": list(input_hashes or []),
                "model_hash": model_hash,
                "prompt_hash": prompt_hash,
                "rule_version": rule_version,
                "details": details,
                "prev_hash": prev_hash,
            }
            canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            rec_hash = hashlib.sha256(canonical).hexdigest()
            record = {**payload, "record_hash": rec_hash}
            if self._hmac_key:
                record["signature"] = hmac.new(self._hmac_key, canonical, hashlib.sha256).hexdigest()
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record


def verify_audit_chain(log_path: Path, *, hmac_key: bytes | None = None) -> tuple[bool, int, str]:
    """Recheck every hash link (and optional HMAC signature) in an audit log."""
    log_path = Path(log_path)
    if not log_path.is_file():
        return False, 0, f"Audit log not found: {log_path}"
    expected_prev = "GENESIS"
    count = 0
    with open(log_path, "r", encoding="utf-8") as f:
        for line_no, raw in enumerate(f, 1):
            s = raw.strip()
            if not s:
                continue
            try:
                rec = json.loads(s)
            except ValueError as exc:
                return False, count, f"Line {line_no}: invalid JSON ({exc})"
            if rec.get("prev_hash") != expected_prev:
                return False, count, f"Line {line_no}: prev_hash mismatch (expected {expected_prev}, got {rec.get('prev_hash')})"
            rec_hash = rec.get("record_hash")
            sig = rec.get("signature")
            body = {k: v for k, v in rec.items() if k not in ("record_hash", "signature")}
            canonical = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
            calc_hash = hashlib.sha256(canonical).hexdigest()
            if calc_hash != rec_hash:
                return False, count, f"Line {line_no}: record_hash tampered (expected {calc_hash}, got {rec_hash})"
            if hmac_key is not None:
                expected_sig = hmac.new(hmac_key, canonical, hashlib.sha256).hexdigest()
                if not sig or not hmac.compare_digest(str(sig), expected_sig):
                    return False, count, f"Line {line_no}: HMAC signature invalid"
            expected_prev = rec_hash
            count += 1
    return True, count, f"Verified {count} intact audit record(s)."
