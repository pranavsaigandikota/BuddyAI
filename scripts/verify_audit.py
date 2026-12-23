"""Standalone offline audit-chain & evidence verifier (runs without BuddyAI).

Usage:
    python scripts/verify_audit.py <path/to/audit_chain.jsonl> [--evidence <bundle.json>]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path


def verify_chain(log_path: Path) -> tuple[bool, int, str]:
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
                return False, count, f"Line {line_no}: prev_hash mismatch"
            rec_hash = rec.get("record_hash")
            body = {k: v for k, v in rec.items() if k not in ("record_hash", "signature")}
            canonical = json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
            calc_hash = hashlib.sha256(canonical).hexdigest()
            if calc_hash != rec_hash:
                return False, count, f"Line {line_no}: record_hash tampered"
            expected_prev = rec_hash
            count += 1
    return True, count, f"OK: verified {count} hash-chained audit record(s). Note: proves records were not altered, not that answers are clinically/legally correct."


def verify_evidence_bundle(bundle_path: Path) -> tuple[bool, str]:
    data = json.loads(bundle_path.read_text(encoding="utf-8"))
    pages = data.get("pages") or {}
    fields = data.get("fields") or []
    for fld in fields:
        if fld.get("status") == "found":
            doc_pages = pages.get(fld.get("document_hash"), {})
            page_txt = doc_pages.get(str(fld.get("page"))) or doc_pages.get(fld.get("page")) or ""
            q = re.sub(r"\s+", " ", (fld.get("quoted_text") or "").strip()).lower()
            p = re.sub(r"\s+", " ", page_txt).lower()
            if not q or q not in p:
                return False, f"Field '{fld.get('name')}' quote not found at page {fld.get('page')}"
    return True, f"OK: verified {len(fields)} evidence-linked field(s)."


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline verifier for BuddyAI Regulated audit logs.")
    parser.add_argument("audit_log", type=Path, help="Path to audit_chain.jsonl")
    parser.add_argument("--evidence", type=Path, default=None, help="Optional evidence bundle JSON")
    args = parser.parse_args()

    ok, _count, msg = verify_chain(args.audit_log)
    print(msg)
    if not ok:
        return 1
    if args.evidence:
        ok_ev, msg_ev = verify_evidence_bundle(args.evidence)
        print(msg_ev)
        if not ok_ev:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
