"""Tests for the allowlisted Render-to-Pi action queue."""
import os
import sys
import datetime
import unittest
from unittest.mock import patch

import mongomock

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from utils import remote_actions


class RemoteActionQueueTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().ticket_bot
        self.db_patch = patch.object(remote_actions, "get_shared_db", return_value=self.db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.role_patch = patch.dict(os.environ, {"SERVICE_ROLE": "all"})
        self.role_patch.start()
        self.addCleanup(self.role_patch.stop)

    def enqueue(self, **overrides):
        values = {
            "action": "get_member_roles",
            "payload": {"user_id": "123456789012345678"},
            "requested_by": "987654321098765432",
        }
        values.update(overrides)
        return remote_actions.enqueue_remote_action(**values)

    def test_only_allowlisted_actions_are_accepted(self):
        with self.assertRaises(ValueError):
            self.enqueue(action="execute_python", payload={"code": "print(1)"})

    def test_guild_metadata_action_accepts_only_empty_payload(self):
        job = self.enqueue(action="get_guild_metadata", payload={})
        self.assertEqual(job["payload"], {})
        with self.assertRaises(ValueError):
            self.enqueue(action="get_guild_metadata", payload={"guild_id": "123"})

    def test_payload_is_validated_and_normalized(self):
        job = self.enqueue(payload={"user_id": "123456789012345678"})
        self.assertEqual(job["payload"], {"user_id": "123456789012345678"})
        with self.assertRaises(ValueError):
            self.enqueue(payload={"user_id": "123456789012345678", "extra": "unexpected"})
        with self.assertRaises(ValueError):
            self.enqueue(payload={"user_id": "not-a-discord-id"})

    def test_idempotency_key_creates_only_one_job(self):
        first = self.enqueue(idempotency_key="same-request")
        second = self.enqueue(idempotency_key="same-request")
        self.assertEqual(first["_id"], second["_id"])
        self.assertEqual(self.db[remote_actions.COLLECTION_NAME].count_documents({}), 1)

    def test_idempotency_key_cannot_be_reused_for_another_request(self):
        self.enqueue(idempotency_key="fixed-key")
        with self.assertRaises(ValueError):
            self.enqueue(
                action="get_member_roles",
                payload={"user_id": "111111111111111111"},
                requested_by="987654321098765432",
                idempotency_key="fixed-key",
            )

    def test_bot_claims_pending_job_and_completes_it(self):
        job = self.enqueue()
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            claimed = remote_actions.claim_remote_action("pi-worker")
            self.assertEqual(claimed["_id"], job["_id"])
            self.assertEqual(claimed["status"], "processing")
            self.assertTrue(remote_actions.complete_remote_action(
                job["_id"], "pi-worker", {"roles": ["1", "2"]}
            ))
        stored = self.db[remote_actions.COLLECTION_NAME].find_one({"_id": job["_id"]})
        self.assertEqual(stored["status"], "completed")
        self.assertEqual(stored["result"], {"roles": ["1", "2"]})

    def test_result_larger_than_previous_limit_is_accepted(self):
        job = self.enqueue()
        result = {"metadata": "x" * 40_000}
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            remote_actions.claim_remote_action("pi-worker")
            self.assertTrue(remote_actions.complete_remote_action(
                job["_id"], "pi-worker", result
            ))
        stored = self.db[remote_actions.COLLECTION_NAME].find_one({"_id": job["_id"]})
        self.assertEqual(stored["result"], result)

    def test_result_over_configured_limit_is_rejected(self):
        job = self.enqueue()
        result = "x" * remote_actions.MAX_RESULT_BYTES
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            remote_actions.claim_remote_action("pi-worker")
            with self.assertRaisesRegex(ValueError, "result is too large"):
                remote_actions.complete_remote_action(job["_id"], "pi-worker", result)

    def test_web_role_cannot_claim_or_complete_jobs(self):
        job = self.enqueue()
        with patch.dict(os.environ, {"SERVICE_ROLE": "web"}):
            with self.assertRaises(RuntimeError):
                remote_actions.claim_remote_action("web-worker")
            with self.assertRaises(RuntimeError):
                remote_actions.complete_remote_action(job["_id"], "web-worker", {})
            with self.assertRaises(RuntimeError):
                remote_actions.renew_remote_action_lease(job["_id"], "web-worker")

    def test_only_current_lease_owner_can_complete(self):
        job = self.enqueue()
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            remote_actions.claim_remote_action("worker-a")
            self.assertFalse(remote_actions.complete_remote_action(
                job["_id"], "worker-b", {"ok": True}
            ))
            self.assertTrue(remote_actions.complete_remote_action(
                job["_id"], "worker-a", {"ok": True}
            ))

    def test_current_owner_can_renew_active_lease(self):
        job = self.enqueue()
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            claimed = remote_actions.claim_remote_action("pi-worker")
            original_expiry = claimed["lease_expires_at"]
            self.assertTrue(remote_actions.renew_remote_action_lease(
                job["_id"], "pi-worker", lease_seconds=90
            ))
        stored = self.db[remote_actions.COLLECTION_NAME].find_one({"_id": job["_id"]})
        self.assertGreater(stored["lease_expires_at"], original_expiry)

    def test_expired_lease_cannot_be_renewed_completed_or_failed(self):
        job = self.enqueue()
        collection = self.db[remote_actions.COLLECTION_NAME]
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            remote_actions.claim_remote_action("pi-worker")
            collection.update_one(
                {"_id": job["_id"]},
                {"$set": {"lease_expires_at": datetime.datetime.now(datetime.timezone.utc)
                    - datetime.timedelta(seconds=1)}},
            )
            self.assertFalse(remote_actions.renew_remote_action_lease(
                job["_id"], "pi-worker"
            ))
            self.assertFalse(remote_actions.complete_remote_action(
                job["_id"], "pi-worker", {"ok": True}
            ))
            self.assertFalse(remote_actions.fail_remote_action(
                job["_id"], "pi-worker", "late failure"
            ))
        stored = collection.find_one({"_id": job["_id"]})
        self.assertEqual(stored["status"], "processing")

    def test_failed_job_is_released_for_retry(self):
        job = self.enqueue()
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            remote_actions.claim_remote_action("pi-worker")
            self.assertTrue(remote_actions.fail_remote_action(
                job["_id"], "pi-worker", "temporary failure", retry_delay_seconds=1
            ))
        stored = self.db[remote_actions.COLLECTION_NAME].find_one({"_id": job["_id"]})
        self.assertEqual(stored["status"], "pending")
        self.assertIsNone(stored["claimed_by"])
        self.assertIn("temporary failure", stored["error"])

    def test_expired_lease_can_be_reclaimed(self):
        job = self.enqueue()
        collection = self.db[remote_actions.COLLECTION_NAME]
        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            first = remote_actions.claim_remote_action("worker-a")
            collection.update_one(
                {"_id": job["_id"]},
                {"$set": {"lease_expires_at": datetime.datetime.now(datetime.timezone.utc)
                    - datetime.timedelta(seconds=1)}},
            )
            second = remote_actions.claim_remote_action("worker-b")
        self.assertEqual(first["_id"], second["_id"])
        self.assertEqual(second["claimed_by"], "worker-b")
        self.assertEqual(second["attempts"], 2)

    def test_expired_final_attempt_is_marked_failed_instead_of_stuck(self):
        job = self.enqueue()
        collection = self.db[remote_actions.COLLECTION_NAME]
        expired = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
        collection.update_one(
            {"_id": job["_id"]},
            {"$set": {
                "status": "processing",
                "attempts": remote_actions.MAX_ATTEMPTS,
                "claimed_by": "crashed-worker",
                "lease_expires_at": expired,
            }},
        )

        with patch.dict(os.environ, {"SERVICE_ROLE": "bot"}):
            self.assertIsNone(remote_actions.claim_remote_action("replacement-worker"))

        stored = collection.find_one({"_id": job["_id"]})
        self.assertEqual(stored["status"], "failed")
        self.assertIsNone(stored["claimed_by"])
        self.assertIsNone(stored["lease_expires_at"])
        self.assertIn("maximum number of attempts", stored["error"])

    def test_job_lookup_can_be_scoped_to_requester(self):
        job = self.enqueue()
        self.assertIsNone(remote_actions.get_remote_action(
            job["_id"], requested_by="111111111111111111"
        ))
        self.assertEqual(
            remote_actions.get_remote_action(
                job["_id"], requested_by="987654321098765432"
            )["status"],
            "pending",
        )


class StaleLookupExpiryTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().ticket_bot
        for target in (remote_actions,):
            patcher = patch.object(target, "get_shared_db", return_value=self.db)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, {"SERVICE_ROLE": "all"})
        env.start()
        self.addCleanup(env.stop)

    def test_stale_dashboard_lookups_are_expired_not_replayed(self):
        old = remote_actions.enqueue_remote_action(
            "get_guild_metadata", {}, "987654321098765432")
        self.db[remote_actions.COLLECTION_NAME].update_one(
            {"_id": old["_id"]},
            {"$set": {"created_at": datetime.datetime.now(datetime.timezone.utc)
                      - datetime.timedelta(seconds=remote_actions.EPHEMERAL_MAX_AGE_SECONDS + 5)}},
        )
        fresh = remote_actions.enqueue_remote_action(
            "get_guild_metadata", {}, "987654321098765432")

        claimed = remote_actions.claim_remote_action("pi-1")

        self.assertEqual(claimed["_id"], fresh["_id"])
        expired = self.db[remote_actions.COLLECTION_NAME].find_one({"_id": old["_id"]})
        self.assertEqual(expired["status"], "failed")

    def test_old_publish_jobs_are_still_claimed(self):
        job = remote_actions.enqueue_remote_action(
            "sync_native_pin_permissions", {}, "987654321098765432")
        self.db[remote_actions.COLLECTION_NAME].update_one(
            {"_id": job["_id"]},
            {"$set": {"created_at": datetime.datetime.now(datetime.timezone.utc)
                      - datetime.timedelta(hours=1)}},
        )
        claimed = remote_actions.claim_remote_action("pi-1")
        self.assertEqual(claimed["_id"], job["_id"])


if __name__ == "__main__":
    unittest.main()
