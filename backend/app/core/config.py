import os
import secrets
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[3]
load_dotenv(BASE_DIR / "backend" / ".env")


def normalize_database_url(database_url: str) -> str:
    if database_url.startswith("postgres://"):
        return "postgresql+psycopg://" + database_url.removeprefix("postgres://")
    if database_url.startswith("postgresql://"):
        return "postgresql+psycopg://" + database_url.removeprefix("postgresql://")
    return database_url


def resolve_session_settings(
    app_env: str,
    session_secret: str | None,
    secure_cookie_setting: str | None,
) -> tuple[str, bool]:
    is_production = app_env.strip().casefold() == "production"
    secret = (session_secret or "").strip()
    if is_production and not secret:
        raise RuntimeError("SESSION_SECRET must be set in production.")

    secure_cookie = (
        secure_cookie_setting.strip().casefold() == "true"
        if secure_cookie_setting is not None
        else is_production
    )
    if is_production and not secure_cookie:
        raise RuntimeError("SESSION_COOKIE_SECURE must be true in production.")

    return secret or secrets.token_urlsafe(32), secure_cookie


APP_ENV = os.getenv("APP_ENV", "development").strip().casefold() or "development"
DATABASE_URL = normalize_database_url(
    os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'price_tracker.db'}")
)
TRACKING_INTERVAL_HOURS = int(os.getenv("TRACKING_INTERVAL_HOURS", "12"))
SESSION_SECRET, SESSION_COOKIE_SECURE = resolve_session_settings(
    APP_ENV,
    os.getenv("SESSION_SECRET"),
    os.getenv("SESSION_COOKIE_SECURE"),
)
SERPAPI_API_KEY = os.getenv("SERPAPI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USERNAME = os.getenv("SMTP_USERNAME")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_WHATSAPP_FROM = os.getenv("TWILIO_WHATSAPP_FROM")
