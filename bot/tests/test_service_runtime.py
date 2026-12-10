"""Tests for the shared split-service runtime heartbeat."""
import datetime
import os
import sys
import unittest
from unittest.mock import patch

import mongomock

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from utils import service_runtime


class ServiceRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().ticket_bot
        self.db_patch = patch.object(service_runtime, "get_db", return_value=self.db)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.role_patch = patch.dict(os.environ, {"SERVICE_ROLE": "all"})
        self.role_patch.start()
        self.addCleanup(self.role_patch.stop)

    def test_role_defaults_to_combined_and_rejects_unknown_values(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(service_runtime.get_service_role(), "all")
        with patch.dict(os.environ, {"SERVICE_ROLE": "web"}):
            self.assertTrue(service_runtime.serves_web())
            self.assertFalse(service_runtime.runs_bot())
        with patch.dict(os.environ, {"SERVICE_ROLE": "invalid"}):
            with self.assertRaises(ValueError):
                service_runtime.get_service_role()

    def test_heartbeat_is_published_and_read_as_online(self):
        service_runtime.publish_bot_heartbeat({
            "online": True,
            "latency_ms": 42,
            "guild_count": 3,
            "untrusted_field": "must not be stored",
        })
        result = service_runtime.read_bot_heartbeat()
        self.assertTrue(result["online"])
        self.assertFalse(result["stale"])
        self.assertEqual(result["latency_ms"], 42)
        self.assertNotIn("untrusted_field", result)

    def test_stale_heartbeat_is_reported_offline(self):
        old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=300)
        self.db.bot_runtime_status.insert_one({
            "_id": service_runtime.HEARTBEAT_ID,
            "online": True,
            "updated_at": old,
        })
        result = service_runtime.read_bot_heartbeat(max_age_seconds=120)
        self.assertFalse(result["online"])
        self.assertTrue(result["stale"])

    def test_web_role_cannot_publish_heartbeat(self):
        with patch.dict(os.environ, {"SERVICE_ROLE": "web"}):
            with self.assertRaises(RuntimeError):
                service_runtime.publish_bot_heartbeat({"online": True})

    def test_missing_database_fails_closed(self):
        with patch.object(service_runtime, "get_db", return_value=None):
            with self.assertRaises(RuntimeError):
                service_runtime.read_bot_heartbeat()


if __name__ == "__main__":
    unittest.main()
