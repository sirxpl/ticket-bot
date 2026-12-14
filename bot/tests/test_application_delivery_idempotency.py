import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cogs import carry_applications as module


class ApplicationDeliveryIdempotencyTests(unittest.IsolatedAsyncioTestCase):
    def test_delivery_nonce_is_stable_and_purpose_scoped(self):
        review = module._delivery_nonce("application-123", "review-channel")
        self.assertEqual(review, module._delivery_nonce("application-123", "review-channel"))
        self.assertNotEqual(review, module._delivery_nonce("application-123", "confirmation-dm"))
        self.assertEqual(len(review), 24)

    async def test_review_channel_send_uses_stable_nonce(self):
        application_id = "application-123"
        channel = SimpleNamespace(id=22222222222222222, send=AsyncMock(
            return_value=SimpleNamespace(id=33333333333333333)
        ))
        bot = SimpleNamespace(get_channel=lambda channel_id: channel)
        cog = module.CarryApplicationsCog.__new__(module.CarryApplicationsCog)
        cog.bot = bot
        cog._registered_application_ids = set()
        application = {
            "application_id": application_id,
            "user_id": "11111111111111111",
            "username": "Applicant",
        }

        with (
            patch.object(module, "get_settings", return_value={
                "carry_application_delivery": {"mode": "bot", "channel_id": str(channel.id)}
            }),
            patch.object(module, "_review_url", return_value="https://example.test/review"),
            patch.object(module, "ApplicationReviewView", return_value=object()),
            patch.object(module, "update_application_notification", return_value=True),
        ):
            await cog._deliver_application(application)

        kwargs = channel.send.await_args.kwargs
        self.assertEqual(kwargs["nonce"], module._delivery_nonce(application_id, "review-channel"))
        self.assertIsNotNone(kwargs.get("allowed_mentions"))

    async def test_confirmation_dm_uses_stable_nonce(self):
        application_id = "application-456"
        recipient = SimpleNamespace(send=AsyncMock())
        bot = SimpleNamespace(get_user=lambda user_id: recipient)
        cog = module.CarryApplicationsCog.__new__(module.CarryApplicationsCog)
        cog.bot = bot

        await cog._deliver_applicant_confirmation({
            "application_id": application_id,
            "user_id": "11111111111111111",
        })

        kwargs = recipient.send.await_args.kwargs
        self.assertEqual(kwargs["nonce"], module._delivery_nonce(application_id, "confirmation-dm"))


    async def test_webhook_recovery_matches_author_and_exact_application_marker(self):
        application_id = "application-789"
        expected = SimpleNamespace(
            id=444,
            webhook_id=123,
            components=[
                SimpleNamespace(
                    content=f"## Carry Team Application\\n**Application ID:** `{application_id}`",
                    children=[],
                )
            ],
        )
        unrelated_author = SimpleNamespace(
            id=445,
            webhook_id=999,
            components=[SimpleNamespace(content=f"**Application ID:** `{application_id}`", children=[])],
        )

        class Channel:
            async def history(self, limit):
                self.limit = limit
                for message in (unrelated_author, expected):
                    yield message

        channel = Channel()
        found = await module._find_existing_webhook_review_message(
            channel, 123, application_id
        )
        self.assertIs(found, expected)
        self.assertEqual(channel.limit, 100)

    async def test_delivery_recovers_webhook_message_without_resending(self):
        application_id = "application-recover"
        guild = SimpleNamespace(id=111)
        existing_message = SimpleNamespace(
            id=777,
            webhook_id=123,
            components=[
                SimpleNamespace(
                    content=f"**Application ID:** `{application_id}`",
                    children=[],
                )
            ],
        )

        class Channel:
            id = 222
            send = AsyncMock(return_value=SimpleNamespace(id=888))

            async def history(self, limit):
                yield existing_message

        channel = Channel()
        channel.guild = guild
        webhook = SimpleNamespace(
            id=123,
            channel_id=channel.id,
            send=AsyncMock(),
        )
        webhook_factory = SimpleNamespace(fetch=AsyncMock(return_value=webhook))
        bot = SimpleNamespace(
            guilds=[guild],
            get_channel=lambda channel_id: channel,
            fetch_channel=AsyncMock(return_value=channel),
        )
        cog = module.CarryApplicationsCog.__new__(module.CarryApplicationsCog)
        cog.bot = bot
        cog._registered_application_ids = set()
        application = {
            "application_id": application_id,
            "user_id": "11111111111111111",
            "username": "Applicant",
        }

        with (
            patch.object(module, "get_settings", return_value={
                "carry_application_delivery": {
                    "mode": "webhook",
                    "webhook_url": "https://discord.com/api/webhooks/test",
                }
            }),
            patch.object(module, "_review_url", return_value="https://example.test/review"),
            patch.object(module.discord.Webhook, "from_url", return_value=webhook_factory),
            patch.object(module, "ApplicationReviewView", return_value=object()),
            patch.object(module, "update_application_notification") as update,
        ):
            await cog._deliver_application(application)

        webhook.send.assert_not_awaited()
        self.assertTrue(
            any(
                call.kwargs.get("webhook_message_id") == str(existing_message.id)
                for call in update.call_args_list
            )
        )

    async def test_webhook_recovery_returns_none_when_no_exact_marker_exists(self):
        class Channel:
            async def history(self, limit):
                yield SimpleNamespace(
                    id=446,
                    webhook_id=123,
                    components=[
                        SimpleNamespace(content="Application ID: unrelated", children=[])
                    ],
                )

        found = await module._find_existing_webhook_review_message(
            Channel(), 123, "application-789"
        )
        self.assertIsNone(found)

    async def test_webhook_recovery_propagates_history_permission_errors(self):
        class Channel:
            async def history(self, limit):
                raise PermissionError("message history unavailable")
                yield

        with self.assertRaises(PermissionError):
            await module._find_existing_webhook_review_message(
                Channel(), 123, "application-789"
            )


if __name__ == "__main__":
    unittest.main()
