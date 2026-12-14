"""Tests for explicit MongoDB database selection."""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

BOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BOT_DIR not in sys.path:
    sys.path.insert(0, BOT_DIR)

from utils import db


class DatabaseSelectionTests(unittest.TestCase):
    def setUp(self):
        db._client = None
        db._db = None
        db._attempted = False
        db._last_attempt_at = 0.0

        self.env_patch = patch.dict(
            os.environ,
            {"MONGODB_URI": "mongodb://example.invalid/uri_database"},
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

        self.client = MagicMock()
        self.staging_db = MagicMock()
        self.staging_db.name = "ticket_bot_staging"
        self.uri_db = MagicMock()
        self.uri_db.name = "uri_database"
        self.fallback_db = MagicMock()
        self.fallback_db.name = "ticket_bot"

        self.client.__getitem__.return_value = self.staging_db
        self.client.get_default_database.return_value = self.uri_db
        self.client.admin.command.return_value = {"ok": 1}
        self.mongo_patch = patch.object(db, "MongoClient", return_value=self.client)
        self.mongo_patch.start()
        self.addCleanup(self.mongo_patch.stop)

    def tearDown(self):
        db._client = None
        db._db = None
        db._attempted = False
        db._last_attempt_at = 0.0

    def test_explicit_database_name_overrides_uri_database(self):
        with patch.dict(os.environ, {"MONGODB_DATABASE": "ticket_bot_staging"}):
            result = db.get_db()

        self.assertIs(result, self.staging_db)
        self.client.__getitem__.assert_called_once_with("ticket_bot_staging")
        self.client.get_default_database.assert_not_called()

    def test_uri_default_database_is_used_when_no_override_is_set(self):
        result = db.get_db()

        self.assertIs(result, self.uri_db)
        self.client.get_default_database.assert_called_once_with()
        self.client.__getitem__.assert_not_called()

    def test_ticket_bot_fallback_is_used_when_uri_has_no_default_database(self):
        self.client.get_default_database.return_value = None
        self.client.__getitem__.return_value = self.fallback_db

        result = db.get_db()

        self.assertIs(result, self.fallback_db)
        self.client.get_default_database.assert_called_once_with()
        self.client.__getitem__.assert_called_once_with("ticket_bot")


if __name__ == "__main__":
    unittest.main()
