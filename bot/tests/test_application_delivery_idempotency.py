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


if __name__ == "__main__":
    unittest.main()
