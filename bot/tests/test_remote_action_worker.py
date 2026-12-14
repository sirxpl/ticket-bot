import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from utils.remote_action_worker import (
    _dispatch_with_lease,
    dispatch_remote_action,
)


class RemoteActionDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_guild_metadata(self):
        role = SimpleNamespace(id=76543210987654321, name="Staff", position=2, colour=SimpleNamespace(value=123), is_default=lambda: False)
        channel = SimpleNamespace(id=33333333333333333, name="tickets", category_id=44444444444444444, position=1, mention="<#33333333333333333>")
        category = SimpleNamespace(id=44444444444444444, name="Tickets", position=0)
        guild = SimpleNamespace(id=11111111111111111, name="Carry Server", icon=None, roles=[role], text_channels=[channel], categories=[category])
        result = await dispatch_remote_action(SimpleNamespace(guilds=[guild]), "get_guild_metadata", {})
        self.assertEqual(result["guild_id"], str(guild.id))
        self.assertEqual(result["roles"][0]["name"], "Staff")
        self.assertEqual(result["channels"][0]["category_id"], str(category.id))
        self.assertEqual(result["categories"][0]["name"], "Tickets")

    async def test_get_member_roles(self):
        member = SimpleNamespace(id=12345678901234567, roles=[SimpleNamespace(id=76543210987654321)])
        guild = SimpleNamespace(
            id=11111111111111111,
            get_member=lambda user_id: member,
            fetch_member=AsyncMock(),
        )
        bot = SimpleNamespace(guilds=[guild])
        result = await dispatch_remote_action(
            bot, "get_member_roles", {"user_id": str(member.id)}
        )
        self.assertEqual(result["role_ids"], [str(member.roles[0].id)])
        guild.fetch_member.assert_not_awaited()

    async def test_missing_member_is_a_normal_lookup_result(self):
        class FakeNotFound(Exception):
            pass

        guild = SimpleNamespace(
            id=11111111111111111,
            get_member=lambda user_id: None,
            fetch_member=AsyncMock(side_effect=FakeNotFound("not found")),
        )
        bot = SimpleNamespace(guilds=[guild])
        with patch("discord.NotFound", FakeNotFound):
            result = await dispatch_remote_action(
                bot, "get_member_roles", {"user_id": "12345678901234567"}
            )
        self.assertFalse(result["found"])
        self.assertEqual(result["role_ids"], [])

    async def test_trial_schedule_publishes(self):
        message = SimpleNamespace(id=22222222222222222, channel=SimpleNamespace(id=33333333333333333))
        cog = SimpleNamespace(publish_or_update=AsyncMock(return_value=message))
        bot = SimpleNamespace(get_cog=lambda name: cog if name == "TrialSchedule" else None)
        result = await dispatch_remote_action(
            bot, "publish_trial_schedule",
            {"channel_id": "33333333333333333", "force": True},
            job_id="job-trial-123",
        )
        self.assertEqual(result["message_id"], str(message.id))
        cog.publish_or_update.assert_awaited_once_with(
            channel_id=33333333333333333, force=True, operation_id="job-trial-123"
        )

    async def test_ticket_panel_uses_existing_publisher(self):
        cog = SimpleNamespace(
            deploy_panel_from_dashboard=AsyncMock(return_value=(True, "published"))
        )
        bot = SimpleNamespace(get_cog=lambda name: cog if name == "TicketsCog" else None)
        result = await dispatch_remote_action(
            bot, "publish_ticket_panel",
            {"channel_id": "33333333333333333", "draft": {"title": "Test panel"}},
            job_id="job-panel-123",
        )
        self.assertEqual(result["message"], "published")
        self.assertEqual(cog.deploy_panel_from_dashboard.await_args.kwargs["title"], "Test panel")
        self.assertEqual(cog.deploy_panel_from_dashboard.await_args.kwargs["color"], "#58b9ff")
        self.assertEqual(cog.deploy_panel_from_dashboard.await_args.kwargs["operation_id"], "job-panel-123")

    async def test_carry_application_notice(self):
        cog = SimpleNamespace(process_application_notice=AsyncMock())
        bot = SimpleNamespace(get_cog=lambda name: cog if name == "CarryApplicationsCog" else None)
        result = await dispatch_remote_action(
            bot, "process_application_notice", {"application_id": "a" * 32}
        )
        self.assertTrue(result["processed"])
        cog.process_application_notice.assert_awaited_once_with("a" * 32)

    async def test_native_pin_sync(self):
        cog = SimpleNamespace(sync_native_pin_permissions=AsyncMock(return_value={"updated": 2, "failed": 0}))
        bot = SimpleNamespace(get_cog=lambda name: cog if name == "TicketsCog" else None)
        result = await dispatch_remote_action(
            bot, "sync_native_pin_permissions", {}
        )
        self.assertEqual(result, {"updated": 2, "failed": 0})

    async def test_points_log_delivery(self):
        guild = SimpleNamespace(id=44444444444444444)
        cog = SimpleNamespace(_deliver_log=AsyncMock())
        bot = SimpleNamespace(
            get_guild=lambda guild_id: guild,
            get_cog=lambda name: cog if name == "PointsCog" else None,
        )
        result = await dispatch_remote_action(
            bot, "deliver_points_log",
            {"guild_id": str(guild.id), "operation": "manual_add",
             "details": {"user_id": "55555555555555555", "amount": 5}},
            job_id="job_test_points_log",
        )
        self.assertTrue(result["delivered"])
        cog._deliver_log.assert_awaited_once_with(
            guild, "manual_add", _raise_errors=True,
            operation_id="job_test_points_log",
            user_id="55555555555555555", amount=5
        )

    async def test_dispatch_renews_lease_while_action_runs(self):
        async def slow_dispatch(*args):
            await asyncio.sleep(0.04)
            return {"ok": True}

        with (
            patch("utils.remote_action_worker.LEASE_RENEW_INTERVAL_SECONDS", 0.01),
            patch("utils.remote_action_worker.renew_remote_action_lease", return_value=True) as renew,
            patch("utils.remote_action_worker.dispatch_remote_action", new=AsyncMock(side_effect=slow_dispatch)) as dispatch_mock,
        ):
            bot = SimpleNamespace()
            result = await _dispatch_with_lease(
                bot, "job-1", "pi-worker", "test", {}
            )

        self.assertEqual(result, {"ok": True})
        dispatch_mock.assert_awaited_once_with(bot, "test", {}, "job-1")
        self.assertGreaterEqual(renew.call_count, 1)

    async def test_dispatch_is_cancelled_when_lease_is_lost(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow_dispatch(*args):
            started.set()
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with (
            patch("utils.remote_action_worker.LEASE_RENEW_INTERVAL_SECONDS", 0.01),
            patch("utils.remote_action_worker.renew_remote_action_lease", return_value=False),
            patch("utils.remote_action_worker.dispatch_remote_action", new=AsyncMock(side_effect=slow_dispatch)),
        ):
            with self.assertRaisesRegex(RuntimeError, "lease was lost"):
                await _dispatch_with_lease(
                    SimpleNamespace(), "job-2", "pi-worker", "test", {}
                )

        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())

    async def test_unknown_action_is_rejected(self):
        with self.assertRaises(ValueError):
            await dispatch_remote_action(SimpleNamespace(), "arbitrary_code", {})


if __name__ == "__main__":
    unittest.main()
