import asyncio
import smtplib
from email.message import EmailMessage

import httpx

from app.core.config import (
    SMTP_FROM_EMAIL,
    SMTP_HOST,
    SMTP_PASSWORD,
    SMTP_PORT,
    SMTP_USERNAME,
    TELEGRAM_BOT_TOKEN,
    TWILIO_ACCOUNT_SID,
    TWILIO_AUTH_TOKEN,
    TWILIO_WHATSAPP_FROM,
)


class AlertDeliveryError(Exception):
    pass


def provider_configured(channel: str) -> bool:
    if channel == "telegram":
        return bool(TELEGRAM_BOT_TOKEN)
    if channel == "email":
        return bool(SMTP_HOST and SMTP_FROM_EMAIL)
    if channel == "whatsapp":
        return bool(TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_WHATSAPP_FROM)
    return False


def _send_email(recipient: str, subject: str, body: str) -> None:
    message = EmailMessage()
    message["From"] = SMTP_FROM_EMAIL
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as client:
            client.starttls()
            if SMTP_USERNAME:
                client.login(SMTP_USERNAME, SMTP_PASSWORD or "")
            client.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        raise AlertDeliveryError("Email delivery failed. Check the SMTP configuration.") from exc


async def send_notification(channel: str, recipient: str, subject: str, message: str) -> None:
    if not provider_configured(channel):
        raise AlertDeliveryError(f"{channel.title()} notifications are not configured.")

    if channel == "email":
        await asyncio.to_thread(_send_email, recipient, subject, message)
        return

    if channel == "telegram":
        endpoint = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        payload = {"chat_id": recipient, "text": message}
    elif channel == "whatsapp":
        endpoint = (
            f"https://api.twilio.com/2010-04-01/Accounts/"
            f"{TWILIO_ACCOUNT_SID}/Messages.json"
        )
        payload = {
            "From": TWILIO_WHATSAPP_FROM,
            "To": f"whatsapp:{recipient}",
            "Body": f"{subject}\n\n{message}",
        }
    else:
        raise AlertDeliveryError("Unsupported notification channel.")

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            if channel == "telegram":
                response = await client.post(endpoint, json=payload)
            else:
                response = await client.post(
                    endpoint,
                    data=payload,
                    auth=(TWILIO_ACCOUNT_SID or "", TWILIO_AUTH_TOKEN or ""),
                )
    except httpx.HTTPError as exc:
        raise AlertDeliveryError(f"{channel.title()} delivery failed due to a network error.") from exc

    if response.status_code >= 400:
        raise AlertDeliveryError(
            f"{channel.title()} rejected the message. Check the provider credentials and recipient."
        )
    if channel == "telegram":
        try:
            result = response.json()
        except ValueError as exc:
            raise AlertDeliveryError("Telegram returned an unreadable response.") from exc
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise AlertDeliveryError("Telegram rejected the message. Check the bot token and chat ID.")
