"""Tests for retry-safe dashboard trial schedule publishing."""
import asyncio
import hashlib
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from cogs.trial_schedule import TrialSchedule


class TrialScheduleIdempotencyTests(unittest.TestCase):
    def _make_cog(self):
        message = SimpleNamespace(id=456, channel=SimpleNamespace(id=123))
        channel = SimpleNamespace(send=AsyncMock(return_value=message))
        bot = SimpleNamespace(
            get_channel=Mock(return_value=channel),
            fetch_channel=AsyncMock(),
        )
        cog = TrialSchedule.__new__(TrialSchedule)
        cog.bot = bot
        cog._last_slot = None
        cog._update_lock = asyncio.Lock()
        cog._rate_limit_until = 0.0
        cog._rate_limit_failures = 0
        cog._forbidden_channel_id = None
        return cog, channel, message

    def test_queued_publish_uses_stable_nonce_for_job(self):
        cog, channel, message = self._make_cog()
        config = {"channel_id": "123", "display_mode": "embed"}
        with (
            patch("cogs.trial_schedule.get_trial_schedule_settings", return_value=config),
            patch("cogs.trial_schedule.build_trial_schedule_embed", return_value=(object(), 7)),
            patch("cogs.trial_schedule.trial_schedule_message", return_value={"content": "schedule"}),
            patch("cogs.trial_schedule.save_trial_schedule_settings") as save,
        ):
            result = asyncio.run(cog.publish_or_update(
                channel_id=123, force=True, operation_id="job-trial-123"
            ))

        self.assertIs(result, message)
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(
            kwargs["nonce"],
            hashlib.sha256(b"job-trial-123").hexdigest()[:24],
        )
        save.assert_called_once_with({"channel_id": "123", "message_id": "456"})

    def test_normal_publish_does_not_reuse_a_nonce(self):
        cog, channel, _ = self._make_cog()
        config = {"channel_id": "123", "display_mode": "embed"}
        with (
            patch("cogs.trial_schedule.get_trial_schedule_settings", return_value=config),
            patch("cogs.trial_schedule.build_trial_schedule_embed", return_value=(object(), 7)),
            patch("cogs.trial_schedule.trial_schedule_message", return_value={"content": "schedule"}),
            patch("cogs.trial_schedule.save_trial_schedule_settings"),
        ):
            asyncio.run(cog.publish_or_update(channel_id=123, force=True))

        self.assertNotIn("nonce", channel.send.await_args.kwargs)


if __name__ == "__main__":
    unittest.main()
