import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import mongomock

from cogs import dm
from utils import dm_presets, storage


class PresetTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(storage, "get_db", return_value=mongomock.MongoClient().db)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_presets(self):
        self.assertEqual(len(dm_presets.get_presets()), 1)
        dm_presets.add_preset("Warning", "Security", "rule breaks")
        with self.assertRaises(ValueError):
            dm_presets.add_preset("warning", "", "")
        for preset in dm_presets.get_presets():
            dm_presets.remove_preset(preset["id"])
        self.assertEqual(dm_presets.get_presets(), [])

    def test_saved_inputs_are_per_admin(self):
        dm_presets.add_saved(1, "default", "hello")
        self.assertEqual(len(dm_presets.get_saved(1)), 1)
        self.assertEqual(dm_presets.get_saved(2), [])


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_form_and_fallback(self):
        cog = dm.DirectMessage(MagicMock())
        target = MagicMock()
        target.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "closed"))
        view = dm.PreviewView(cog, 1, target, None)
        view.preset, view.message, view.image = {"title": "T", "id": "x"}, "hi", None
        guild = SimpleNamespace(name="Cryobloom", icon=None)
        self.assertEqual((await view.deliver(guild))[0], "failed")
        form = dm.DMForm(view, dm_presets.DEFAULT_PRESETS)
        self.assertEqual(len(form.to_dict()["components"]), 3)
        self.assertEqual(len(dm.StartView(cog, 1, target, None).children), 2)
        self.assertEqual(cog.claim_send(1), 0)
        self.assertGreater(cog.claim_send(1), 0)
