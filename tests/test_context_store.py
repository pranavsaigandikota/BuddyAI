"""Persistence, provenance, deletion and approval contracts; no hardware imports."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from buddy_context_store import ContextStore


class ContextStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "context.sqlite"
        self.store = ContextStore(self.path)
        self.now = datetime.now(timezone.utc)
        self.future = (self.now + timedelta(days=2)).isoformat()

    def tearDown(self):
        self.tmp.cleanup()

    def memory(self, **changes):
        return self.store.save_memory({"source": "terminal:window-42", "project": "uKnight",
                                       "kind": "terminal", "text": "TypeError in setup flow",
                                       "captured_at": self.now.isoformat(), **changes})

    def reminder(self, **changes):
        return self.store.propose_reminder(**{"title": "Fix setup TypeError", "due_at": self.future,
            "evidence": [self.memory()], "project": "uKnight", **changes})

    def test_revision_search_only_returns_current_provenance(self):
        first = self.memory(id="error-1")
        second = self.memory(id="error-1", text="Resolved TypeError; new network timeout")
        found = self.store.search("timeout", project="uknight")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["revision"], 2)
        self.assertEqual(found[0]["source"], first["source"])
        self.assertEqual(found[0]["retrieval"]["method"], "keyword-recency-heuristic")
        with self.assertRaises(ValueError):
            self.memory(id="error-1", revision=1)

    def test_project_is_a_hard_boundary(self):
        self.memory(id="a", project="uKnight")
        self.memory(id="b", project="uKnight-admin")
        self.assertEqual([m["id"] for m in self.store.search("TypeError", project="uKnight")], ["a"])

    def test_expired_and_explicitly_stale_memories_are_excluded(self):
        self.memory(id="expired", expires_at=(self.now - timedelta(seconds=1)).isoformat())
        self.memory(id="stale", stale=True)
        self.memory(id="fresh")
        self.assertEqual([m["id"] for m in self.store.search("TypeError")], ["fresh"])

    def test_keyword_relevance_precedes_recency(self):
        self.memory(id="older", text="TypeError setup", captured_at=(self.now - timedelta(days=1)).isoformat())
        self.memory(id="newer", text="TypeError")
        self.assertEqual([m["id"] for m in self.store.search("TypeError setup")], ["older", "newer"])

    def test_memory_requires_source_and_aware_timestamp(self):
        with self.assertRaises(ValueError):
            self.memory(source="")
        with self.assertRaises(ValueError):
            self.memory(captured_at="2026-12-12T10:00:00")

    def test_no_reminder_exists_before_confirmation(self):
        action = self.reminder()
        self.assertEqual(action["status"], "proposed")
        self.assertIsNone(action["receipt"])
        self.assertEqual(self.store.list_reminders(), [])
        result = self.store.confirm_action(action["id"])
        self.assertEqual(result["status"], "verified")
        self.assertTrue(result["receipt"]["verified"])
        self.assertEqual(result["receipt"]["delivery"], "stored_locally")
        self.assertEqual(self.store.list_reminders()[0]["evidence"][0]["source"], "terminal:window-42")

    def test_simultaneous_confirmation_creates_one_reminder(self):
        action = self.reminder()
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: self.store.confirm_action(action["id"]), range(4)))
        self.assertEqual(len(self.store.list_reminders()), 1)
        self.assertEqual(len({r["receipt"]["reminder_id"] for r in receipts}), 1)

    def test_idempotency_survives_restart_and_rejects_argument_changes(self):
        evidence = [self.memory()]
        first = self.reminder(evidence=evidence, idempotency_key="request-123")
        store = ContextStore(self.path)
        replay = store.propose_reminder("Fix setup TypeError", self.future, evidence, project="uKnight", idempotency_key="request-123")
        self.assertEqual(first["id"], replay["id"])
        with self.assertRaises(ValueError):
            store.propose_reminder("Different action", self.future, evidence, project="uKnight", idempotency_key="request-123")

    def test_naive_and_past_due_times_are_rejected(self):
        for due in ("2030-01-01T12:00:00", (self.now - timedelta(days=1)).isoformat(), "tomorrow"):
            with self.subTest(due=due), self.assertRaises(ValueError):
                self.reminder(due_at=due)

    def test_rejected_action_cannot_be_confirmed(self):
        action = self.reminder()
        self.assertEqual(self.store.reject_action(action["id"])["status"], "rejected")
        with self.assertRaises(ValueError):
            self.store.confirm_action(action["id"])
        self.assertEqual(self.store.list_reminders(), [])

    def test_deleted_evidence_redacts_all_linked_copies(self):
        memory = self.memory(id="sensitive-context", text="private failure text")
        workspace = self.store.save_workspace({"project": "uKnight", "items": [memory]})
        action = self.reminder(evidence=[memory], workspace=workspace)
        self.store.confirm_action(action["id"])
        self.assertTrue(self.store.delete_memory(memory["id"]))
        self.assertFalse(self.store.delete_memory(memory["id"]))
        self.assertEqual(self.store.search("private"), [])
        reminder = self.store.list_reminders()[0]
        self.assertEqual(reminder["evidence"], [{"id": memory["id"], "deleted": True}])
        self.assertNotIn("private failure text", json.dumps(reminder))
        self.assertNotIn("private failure text", json.dumps(self.store.get_workspace(workspace["id"])))
        self.assertNotIn("private failure text", json.dumps(self.store.get_action(action["id"])))
        with self.assertRaises(ValueError):
            self.memory(id=memory["id"])

    def test_deleted_proposed_evidence_blocks_confirmation(self):
        memory = self.memory()
        action = self.reminder(evidence=[memory])
        self.store.delete_memory(memory["id"])
        with self.assertRaises(ValueError):
            self.store.confirm_action(action["id"])

    def test_workspace_capture_is_immutable_and_previous_is_project_scoped(self):
        first = self.store.save_workspace({"project": "uKnight", "captured_at": (self.now - timedelta(hours=2)).isoformat(), "urls": ["https://example.com/notes"]})
        self.store.save_workspace({"project": "other", "captured_at": self.now.isoformat()})
        self.store.save_workspace({"project": "uKnight", "captured_at": self.now.isoformat()})
        previous = self.store.latest_workspace("uKnight", before=(self.now - timedelta(minutes=1)).isoformat())
        self.assertEqual(previous["id"], first["id"])

    def test_restore_confirmation_is_approval_not_success(self):
        workspace = self.store.save_workspace({"project": "uKnight", "urls": ["https://example.com"]})
        action = self.store.propose_restore(workspace)
        with self.assertRaises(ValueError):
            self.store.record_restore_result(action["id"], [{"verified": True}])
        approved = self.store.confirm_action(action["id"])
        self.assertEqual(approved["status"], "approved")
        self.assertFalse(approved["receipt"]["verified"])
        actual = self.store.record_restore_result(action["id"], [{"kind": "browser", "verified": True}, {"kind": "notes", "verified": False}])
        self.assertEqual(actual["status"], "partial")
        self.assertFalse(actual["receipt"]["verified"])

    def test_empty_restore_result_is_failure(self):
        action = self.store.propose_restore(self.store.save_workspace({"project": "uKnight"}))
        self.store.confirm_action(action["id"])
        self.assertEqual(self.store.record_restore_result(action["id"], [])["status"], "failed")

    def test_due_reminders_are_claimed_once_across_restarts_and_timezones(self):
        due = (self.now + timedelta(days=2)).astimezone(timezone(timedelta(hours=-5))).isoformat()
        action = self.reminder(due_at=due)
        self.store.confirm_action(action["id"])
        self.assertEqual(self.store.claim_due_reminders(self.now), [])
        notified = self.store.claim_due_reminders(self.now + timedelta(days=3))
        self.assertEqual(len(notified), 1)
        self.assertEqual(notified[0]["status"], "notified")
        self.assertEqual(ContextStore(self.path).claim_due_reminders(self.now + timedelta(days=3)), [])


if __name__ == "__main__":
    unittest.main()
