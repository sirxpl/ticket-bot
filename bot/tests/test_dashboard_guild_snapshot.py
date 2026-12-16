"""The web service rebuilds the guild from the Pi's snapshot; it must behave like discord.Guild."""
import importlib
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class GuildSnapshotTests(unittest.TestCase):
    def test_snapshot_roles_support_is_default_method_calls(self):
        main = importlib.import_module("main")
        guild = main._guild_from_snapshot({
            "guild_id": "123456789012345678",
            "name": "Test",
            "roles": [
                {"id": "111111111111111111", "name": "@everyone", "position": 0, "colour": 0, "is_default": True},
                {"id": "222222222222222222", "name": "Staff", "position": 1, "colour": 0, "is_default": False},
            ],
            "channels": [], "categories": [],
        })
        # Exactly what _points_settings.html does.
        visible = [role.name for role in guild.roles if not role.is_default()]
        self.assertEqual(visible, ["Staff"])
        self.assertTrue(guild.get_role(111111111111111111).is_default())
        self.assertFalse(guild.get_role(222222222222222222).is_default())


if __name__ == "__main__":
    unittest.main()
