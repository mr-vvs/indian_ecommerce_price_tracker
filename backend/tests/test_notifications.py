import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.services import notifications


class NotificationProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_telegram_message_to_user_selected_chat(self):
        client = AsyncMock()
        client.__aenter__.return_value = client
        client.post.return_value = SimpleNamespace(
            status_code=200,
            json=lambda: {"ok": True},
        )

        with (
            patch.object(notifications, "TELEGRAM_BOT_TOKEN", "test-token"),
            patch.object(notifications.httpx, "AsyncClient", return_value=client),
        ):
            await notifications.send_notification(
                "telegram",
                "12345",
                "Price dropped",
                "Previous: INR 500, current: INR 450",
            )

        client.post.assert_awaited_once_with(
            "https://api.telegram.org/bottest-token/sendMessage",
            json={
                "chat_id": "12345",
                "text": "Previous: INR 500, current: INR 450",
            },
        )

    async def test_sends_email_using_configured_smtp(self):
        with (
            patch.object(notifications, "provider_configured", return_value=True),
            patch.object(notifications, "_send_email") as send_email,
        ):
            await notifications.send_notification(
                "email",
                "user@example.com",
                "Price dropped",
                "Previous: INR 500, current: INR 450",
            )

        send_email.assert_called_once_with(
            "user@example.com",
            "Price dropped",
            "Previous: INR 500, current: INR 450",
        )

    async def test_rejects_unconfigured_provider(self):
        client = AsyncMock()
        client.__aenter__.return_value = client
        with (
            patch.object(notifications, "TELEGRAM_BOT_TOKEN", None),
            patch.object(notifications.httpx, "AsyncClient", return_value=client),
        ):
            with self.assertRaises(notifications.AlertDeliveryError):
                await notifications.send_notification("telegram", "12345", "Price", "Price dropped")
        client.post.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
